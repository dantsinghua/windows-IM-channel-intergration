from __future__ import annotations
import json
import os
import re
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Optional

from .. import app as api
from ...settings_secrets import VAULT_SCOPE as SETTINGS_VAULT_SCOPE, seal as seal_settings
from ...vault_client import VaultUnavailable
from ..http import ApiError, Request, invalid_field, json_object, reject_invalid
from .mail_connection import _mail_or_503
from .mail_templates import MAIL_SCOPES, _check_route_or_400, _mail_scope_view, _upsert_route_or_503


def register(app, prefix, agent, cfg, _principal, put_settings_mail):
    @app.get(f"{prefix}/settings/{{group}}")
    async def get_settings_group(request: Request, group: str):
        """#88:分组读;``api``/``mail`` 组要 A,其余 R。``*_ref`` 只回引用、密码类字段不出现。"""
        if group not in SETTINGS_GROUPS:
            raise ApiError(404, "TARGET_NOT_FOUND", f"未知配置组:{group}")
        _principal(request, "admin" if group in ADMIN_GROUPS else "read")
        return {"ok": True, "group": group, "data": _group_view(agent, cfg, group)}

    @app.put(f"{prefix}/settings/{{group}}")
    async def put_settings_group(request: Request, group: str):
        """#89,级别 A:整组替换(缺省键回默认);写回 ``agent.toml``(**原子写:临时文件 + rename**)+ 热加载;
        不可热加载的项回 ``restart_required:true``;密码类字段**只写不读**(给 ``secret`` 即写 Vault 并回 ``secret_ref``)。

        🔴 ``AgentConfig`` 是 frozen dataclass、进程内**不做半截热改**:本端点把整组值原子落盘 + 落
        ``settings['config.<group>']``,并一律回 ``restart_required``(哪些项真能热加载由各模块自己声明,
        02 §3.4.6 没给清单,见 rulings R6-58 (cv))。``resources`` 组直接写 ``resource_pools``。
        """
        p = _principal(request, "admin")
        if group not in SETTINGS_GROUPS:
            raise ApiError(404, "TARGET_NOT_FOUND", f"未知配置组:{group}")
        body = await json_object(request)
        _reject_unknown_keys(cfg, group, body)          # 🔴 在**任何**落库动作之前(含下面的 public_domain)
        warnings: list[str] = []
        if group == "resources":
            return {"ok": True, "group": group, **_put_resources(agent, cfg, body, p.actor)}
        if group == "mail":
            return await put_settings_mail(request)
        pub_given = group == "api" and "public_domain" in body
        pub = body.pop("public_domain", None) if pub_given else None
        if group == "retention":
            checked = _validate_retention(cfg, body)
            body, warnings = checked["value"], checked["warnings"]
        sealed = await _stash_secrets(agent, group, body)  # 🔴 先校验、先写 Vault;以下才落库(Vault 失败 ⇒ 503,库一行不动)
        if pub_given:
            # 与 `_group_view` 同一把键 ⇒ 写进读得回;空串/None = 清除(P-SET 把域名删掉的动作)。
            pub = str(pub).strip() if isinstance(pub, str) else None
            agent.store.settings_set(api.API_PUBLIC_DOMAIN_KEY, pub or None, actor=p.actor)
        for key, ref in sealed.top_refs.items():
            agent.store.settings_set(f"config.{group}.{key}_ref", ref, actor=p.actor)
        body, secret_refs = sealed.body, sealed.top_refs
        agent.store.settings_set(f"config.{group}", body, actor=p.actor)
        written = _write_agent_toml(agent, group, body)
        data = dict(body)
        if group == "api":
            data["public_domain"] = agent.store.settings_get(api.API_PUBLIC_DOMAIN_KEY)   # 与 GET 同形,表单回填不用再拉一次
        return {"ok": True, "group": group, "data": data, "secret_refs": secret_refs,
                "restart_required": True, "config_written": written, "warnings": warnings}


def _put_resources(agent, cfg, body: dict[str, Any], actor: str) -> dict[str, Any]:
    """``resources`` 组直接写 ``resource_pools``(C-40:替代原 `PATCH /resources`)。"""
    quota = body.get("quota_mb") or {}
    reject_invalid(quota and (not isinstance(quota, dict) or any(k not in ("qidian", "qq", "wechat") for k in quota)),
                   "/quota_mb", "bad_quota", "quota_mb 的键须为 qidian|qq|wechat")
    now = agent.clock()
    for pool in ("wsl", "windows"):
        cols: dict[str, Any] = {}
        blob = (body.get("pools") or {}).get(pool) or {}
        for k in ("total_mb", "reserved_mb"):
            if isinstance(blob.get(k), int):
                cols[k] = blob[k]
        if quota:
            cur = dict(agent.store.pool_get(pool)["quota"])
            cur.update({k: int(v) for k, v in quota.items()})
            cols["quota_json"] = json.dumps(cur, ensure_ascii=False)
        if cols:
            cols["source"] = "manual"
            agent.store.pool_set(pool, now_ms=now, **cols)
    agent.store.insert_audit(kind="api", transport="http", actor=actor, action="settings.update",
                             result_code="OK", detail={"group": "resources"}, now_ms=now)
    return {"data": _group_view(agent, cfg, "resources"), "restart_required": False}


async def _stash_secrets(agent, group: str, body: dict[str, Any]):
    """密码类字段**只写不读**(backend-sec-2 起**递归**:嵌套在对象/数组里的密钥同样收走)。

        只做「算出去密后的 body + 把密钥全部写进 Vault」,**不碰库**:调用方在它成功之后才落 ``settings``/``agent.toml``。
        顶层键 Vault 路径 ``settings/<group>/<key>`` 与改前逐字一致;嵌套键原位置换成 ``<key>_ref``(路径见 ``settings_secrets``)。
        Vault 写不进 ⇒ ``503 NOT_READY reason=vault_unavailable``(与账号凭据 / 邮件路由同一口径),整个请求不落库。
        """
    sealed = seal_settings(group, body, agent.store.settings_get(f"config.{group}"))
    try:
        for name, value in sealed.puts:
            await agent.vault.put(name, value, scope=SETTINGS_VAULT_SCOPE)
    except VaultUnavailable as e:
        raise ApiError(503, "NOT_READY", f"凭据保险库不可用({e.reason}),配置未保存",
                       reason="vault_unavailable", retryable=True)
    return sealed


def _write_agent_toml(agent, group: str, body: dict[str, Any]) -> bool:
    """原子写(临时文件 + rename);``config_path`` 没给(开发容器 / 测试)就只落 ``settings``,回 False。"""
    path = getattr(agent, "config_path", None)
    if not path:
        return False
    path = Path(path)
    tmp = None
    try:
        try:
            with path.open(encoding="utf-8", newline="") as saved:
                existing = saved.read()
            mode = path.stat().st_mode & 0o777
        except FileNotFoundError:
            existing, mode = "", 0o600
        updated = _replace_toml_group(existing, group, body)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as f:
            tmp = Path(f.name)
            f.write(updated)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        merged = dict(agent.store.settings_get("config.__all__") or {})
        merged[group] = body
        agent.store.settings_set("config.__all__", merged, actor="system:settings")
        return True
    except (OSError, ValueError) as e:
        api.log.error("写回 agent.toml 失败(%s):配置已落 settings,重启前不会生效", type(e).__name__)
        return False
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


_TOML_TABLE_LINE = re.compile(r"^[ \t]*\[(?:[^\r\n]*)\][ \t]*(?:#[^\r\n]*)?\r?$", re.MULTILINE)


def _replace_toml_group(existing: str, group: str, body: dict[str, Any]) -> str:
    expected = tomllib.loads(existing)
    keep = []
    offset, target = 0, False
    for header in _TOML_TABLE_LINE.finditer(existing):
        try:
            root, = tomllib.loads(header.group().rstrip("\r"))
            # A table-looking line inside a multiline value is not a boundary.
            tomllib.loads(existing[:header.start()])
        except ValueError:
            continue
        if not target:
            keep.append(existing[offset:header.start()])
        offset, target = header.start(), root == group
    if not target:
        keep.append(existing[offset:])
    replacement = _toml_dump({group: body})
    expected.update(tomllib.loads(replacement))
    if "\r\n" in existing:
        replacement = replacement.replace("\n", "\r\n")
    updated = "".join(keep)
    updated = updated + ("" if not updated or updated.endswith("\n") else "\n") + replacement
    if tomllib.loads(updated) != expected:
        raise ValueError("Cannot replace the settings group without changing other values")
    return updated


def _toml_dump(groups: dict[str, Any]) -> str:
    """只发射本项目 `agent.toml` 用得到的标量/数组/字符串(不引第三方 toml 写库)。"""
    def val(v: Any) -> str:
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, (list, tuple)):
            return "[" + ", ".join(val(x) for x in v) + "]"
        if isinstance(v, dict):
            return "{" + ", ".join(f"{key(k)} = {val(x)}" for k, x in v.items()) + "}"
        return json.dumps(str(v), ensure_ascii=False)
    def key(name: str) -> str:
        return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name, ensure_ascii=False)
    lines = ["# 由 PUT /api/v1/settings/{group} 原子写回(02 §3.4.6 #89);手改后重启生效"]
    for name, blob in groups.items():
        if not isinstance(blob, dict):
            continue
        lines.append(f"\n[{name}]")
        lines += [f"{key(k)} = {val(v)}" for k, v in blob.items()]
    return "\n".join(lines) + "\n"

# ------------------------------------------------------------------ #88 / #89 配置分组(02 §3.4.6)
#: §3.4.6 #88 的 ``group`` 枚举;值 = ``AgentConfig`` 上的字段名(``adapters``/``log``/``resources`` 另行组装)
SETTINGS_GROUPS: dict[str, Optional[str]] = {
    "api": "api", "winagent": "winagent", "runtime": "runtime", "pool": "pool", "bus": "bus",
    "adapters": None, "asr": None, "ocr": None, "messages": "messages", "media": "media",
    "retention": "retention", "events": "events", "mail": None, "log": None, "resources": None,
}

ADMIN_GROUPS = ("api", "mail")           # #88 的级别列:`api|mail` 组要 A,其余 R

SECRET_KEYS = ("secret", "password", "token")

DATA_CLASS_DAYS_MAX = 30                 # E-18:数据类 *_days 上限 30(files_days/export_jobs_days 等更严的不受此限)

DATA_CLASS_DAYS_KEYS = ("messages_days", "commands_days", "audit_days", "mail_inbox_rows_days")


def _as_dict(obj: Any) -> dict[str, Any]:
    import dataclasses
    values = ((f.name, getattr(obj, f.name)) for f in dataclasses.fields(obj))
    return {name: list(value) if isinstance(value, tuple) else value for name, value in values}


def _group_view(agent, cfg, group: str) -> dict[str, Any]:
    """``*_ref`` 只回引用不回值;密码类字段一个都不出现(#88)。"""
    if group == "adapters":
        return {"qidian": _as_dict(cfg.qidian), "qq": _as_dict(cfg.qq), "wechat": _as_dict(cfg.wechat_adapter)}
    if group in ("asr", "ocr", "log"):
        # 02 §7.1 有这三段但本期没有消费者(ASR/OCR 是 A.4/A-1 的后续里程碑,log 归 §2.9)⇒ 如实回空对象,不编默认值
        return {}
    if group == "resources":
        snap = agent.pool.snapshot()
        return {"pools": snap["pools"], "quota_mb": snap["quota_mb"]}
    if group == "mail":
        rows = _mail_or_503(agent).ms.routes_list()
        return {"enabled": cfg.mail.enabled, "require_signature": cfg.mail.inbound.require_signature,
                "template_version": cfg.mail.template_version,
                "scopes": {s: _mail_scope_view(None if s == "default" else s, rows) for s in MAIL_SCOPES}}
    field = SETTINGS_GROUPS[group]
    out = {k: v for k, v in _as_dict(getattr(cfg, str(field))).items() if not k.endswith(SECRET_KEYS)}
    if group == "api":
        # 🔴 `public_domain` **不在 agent.toml 里**(07 §2 `[api]` 行逐字:运行期可改、随 settings 备份),
        #    它的唯一存放处 = `settings['api.public_domain']`(02 #102 逐字)。读路径此前只映射 `AgentConfig.api`
        #    的字段 ⇒ `PUT /settings/api {public_domain}` 写得进、`GET /settings/api` 读不回,P-SET 表单回填不了。
        out["public_domain"] = agent.store.settings_get(api.API_PUBLIC_DOMAIN_KEY)
    return out


def _known_setting_keys(cfg, group: str) -> Optional[set[str]]:
    """#89 整组替换时的**已知键集**;``None`` = 本组的键集在规格里没有出处 ⇒ 不做未知键判定。

        - 有配置段的组:键集 = 该段 dataclass 的字段名(``AgentConfig`` 是 02 §7.1 配置总表的落地);
          ``api`` 组另加 ``public_domain``(它不在 ``agent.toml`` 里,唯一存放处是 ``settings``,02 #102)。
        - ``adapters``/``resources``/``mail``:形状由 #88 逐字定死,按那三套顶层键判。
        - ``asr``/``ocr``/``log``:02 §7.1 有段但本期**没有消费者**(``_group_view`` 如实回 ``{}``),
          键集无出处 ⇒ 回 ``None``,维持现状不判(待文档方登记后再收紧)。
        """
    import dataclasses
    group_keys = {"resources": {"pools", "quota_mb"}, "adapters": {"qidian", "qq", "wechat"},
                  "mail": {"enabled", "require_signature", "template_version", "scopes"}}  # #88 R6-58 (ac) 逐字
    if group in group_keys:
        return group_keys[group]
    field = SETTINGS_GROUPS[group]
    if field is None:
        return None
    keys = {f.name for f in dataclasses.fields(getattr(cfg, str(field)))}
    if group == "api":
        keys.add("public_domain")
    return keys


def _reject_unknown_keys(cfg, group: str, body: dict[str, Any]) -> None:
    """#89 **未知键 ⇒ `400 INVALID_ARGS`,整个请求不落库**(总控 2026-09-21 裁决,独立联调 P-3)。

        为什么不能「照单全收」:#89 是**整组替换(缺省键回默认)**,一处键名笔误既不会被写进去、又会把
        同组其它键**静默洗回默认值**(实测 `PUT /settings/retention {"text_days":20}` 回 200 且回显,
        而 `messages_days` 等同时被重置)。显式优于隐式 ⇒ 认不出来的键一律拒,**在任何落库动作之前**拒。
        已知键的语义一个字不变;密码类(``*_secret``/``*_password``/``*_token``)是「只写不读」的入参,
        不在读回的字段里,故按后缀放行(``_stash_secrets`` 收走它们)。
        """
    known = _known_setting_keys(cfg, group)
    if known is None:
        return
    unknown = [k for k in body if k not in known and not k.endswith(SECRET_KEYS)]
    if not unknown:
        return
    details = [{"pointer": "/" + str(k).replace("~", "~0").replace("/", "~1"),     # RFC 6901 转义
                "message": f"{group} 组没有这个配置键", "kind": "unknown_key"} for k in unknown]
    raise ApiError(400, "INVALID_ARGS",
                   f"未知配置键:{', '.join(map(str, unknown))}(#89 是整组替换,收下笔误等于把整组洗回默认)",
                   reason="unknown_key", extra={"details": details})


def _validate_retention(cfg, body: dict[str, Any]) -> dict[str, Any]:
    """#89:数据类 ``*_days > 30`` **按 30 截断并 WARN**(E-18);三级水位顺序非法 → 400。"""
    out, warnings = dict(body), []
    for k in DATA_CLASS_DAYS_KEYS:
        v = out.get(k)
        if isinstance(v, int) and v > DATA_CLASS_DAYS_MAX:
            out[k] = DATA_CLASS_DAYS_MAX
            warnings.append(f"{k}={v} 超过 E-18 上限 30,已按 30 截断")
    warn, high, crit = (out.get("disk_warn_mb"), out.get("disk_high_mb"), out.get("disk_critical_mb"))
    cur = cfg.retention
    warn = cur.disk_warn_mb if warn is None else warn
    high = cur.disk_high_mb if high is None else high
    crit = cur.disk_critical_mb if crit is None else crit
    reject_invalid(not (warn >= high >= crit),
                   "/disk_high_mb", "watermark_order", "须满足 disk_warn_mb ≥ disk_high_mb ≥ disk_critical_mb")
    return {"value": out, "warnings": warnings}


def register_mail(app, prefix, agent, cfg, _principal):
    @app.get(f"{prefix}/settings/mail")
    async def get_settings_mail(request: Request):
        """#88 的 ``mail`` 组(级别 A):``[mail]`` 总开关 + 四块同构 ``scopes``(全局默认 + 三通道)。

        02 #88 只写「只含 `[mail]` 总开关与全局路由的默认值」、没给 ``scopes`` 的逐字形状;
        这里按 01 §2.7.10 的四块卡片给,形态登记在 rulings R6-58 (bs)。``senders[].shortname`` 走 ``/mail/hmac-keys`` 侧反查,不随组下发。
        """
        _principal(request, "admin")
        return {"ok": True, "data": _group_view(agent, cfg, "mail")}

    @app.put(f"{prefix}/settings/mail")
    async def put_settings_mail(request: Request):
        """#89 的 ``mail`` 组(级别 A):按 ``scopes`` 逐块 upsert ``mail_routes``(全局行 ``channel=NULL``),写完 ``reload()``。"""
        _principal(request, "admin")
        mail = _mail_or_503(agent)
        body = await json_object(request)
        _reject_unknown_keys(cfg, "mail", body)         # 与 `PUT /settings/{group}` 同一道门(P-3)
        scopes = body.get("scopes")
        if not isinstance(scopes, dict) or any(s not in MAIL_SCOPES for s in scopes):
            raise invalid_field("/scopes", "bad_scopes", f"scopes 的键须为 {'|'.join(MAIL_SCOPES)}")
        todo = [(name, None if name == "default" else name, blob) for name, blob in scopes.items()
                if isinstance(blob, dict) and blob.get("override", True)]
        for name, channel, blob in todo:           # 先全部校验、再逐块写(非法 secret_ref 不能留下前几块已落库的半截)
            _check_route_or_400(mail, channel, None, blob, pointer=f"/scopes/{name}")
        written = {name: await _upsert_route_or_503(agent, mail, channel, None, blob) for name, channel, blob in todo}
        if isinstance(body.get("enabled"), bool):
            _apply_mail_enabled(bool(body["enabled"]))
        mail.reload()
        return {"ok": True, "written": written}

    def _apply_mail_enabled(enabled: bool) -> None:
        """总开关写进当前进程,并只改 agent.toml 的 ``[mail] enabled``,不重写整份配置。"""
        cfg.mail.enabled = enabled
        path = getattr(agent, "config_path", None)
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except OSError as exc:
            api.log.error("读取 agent.toml 失败,邮件总开关只在本次进程生效: %s", exc)
            return
        setting = "enabled = " + ("true" if enabled else "false")
        headers = [i for i, line in enumerate(lines) if line.strip().startswith("[") and line.strip().endswith("]")]
        start = next((i for i in headers if lines[i].strip() == "[mail]"), None)
        if start is None:
            if lines and lines[-1] != "":
                lines.append("")
            lines.extend(("[mail]", setting))
        else:
            end = next((i for i in headers if i > start), len(lines))
            index = next((i for i in range(start + 1, end) if re.match(r"enabled\s*=", lines[i].strip())), end)
            if index == end:
                lines.insert(index, setting)
            else:
                lines[index] = setting
        tmp = f"{path}.mail.tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("\n".join(lines) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            api.log.error("写回 [mail] enabled 失败,邮件总开关只在本次进程生效: %s", exc)

    return put_settings_mail
