from __future__ import annotations
import json
from typing import Any, Optional

from ...events import iso8601
from ...mail.route_secrets import BadSecretRef, check_route, upsert_route
from ...vault_client import VaultUnavailable
from ..http import (
    ApiError, Request, _json_or_empty, invalid_field, read_authorized_json, reject_invalid,
    require_found,
)
from ..serialize import mail_route_row_view, message_view, strip_secrets
from .audit import record_api_audit, settings_audit
from .messages import visible_message
from .mail_connection import _mail_or_503, _mail_status_single


def _template_or_404(agent, tpl_id: int) -> dict[str, Any]:
    r = agent.store.con.execute("SELECT * FROM mail_templates WHERE id=?", (tpl_id,)).fetchone()
    return dict(require_found(r, "邮件模板不存在:", tpl_id))


def register(app, prefix, agent, _principal):
    # ------------------------------------------------------------------ #103 邮件模板 CRUD(E-4;表 mail_templates)
    #: 🔴 R6-58 (h):02 §3.1 的 CHECK 已改成 ``('ibquote-163-v1','collector-v1','qtrade-v1')``,
    #: ``qtrade-v1`` **直接落库**——原先借用 ``custom`` 格位的映射层(``TEMPLATE_PROFILE_DDL_FALLBACK``)已随之删除。
    #: ``custom`` 这个取值按 R-13 作废,入参给它一律 ``400 profile_custom_removed``。
    TEMPLATE_PROFILES_ALLOWED = ("ibquote-163-v1", "collector-v1", "qtrade-v1")

    def _template_row_view(row: dict[str, Any]) -> dict[str, Any]:
        return {"id": row["id"], "name": row["name"], "kind": row["kind"], "subject_pattern": row["subject_pattern"],
                "body_fields": json.loads(row["body_fields_json"] or "[]"),
                # R6-58 (h):库里存什么就回什么,不再有格位借用
                "compat_profile": row["compat_profile"],
                "version": row["version"], "builtin": bool(row["builtin"]),
                "created_at": iso8601(row["created_ms"]), "updated_at": iso8601(row["updated_ms"])}

    def _template_body(body: dict[str, Any], *, require_all: bool) -> tuple[str, list]:
        for key in ("name", "kind", "subject_pattern"):
            if require_all and (not isinstance(body.get(key), str) or not body[key].strip()):
                raise invalid_field(f"/{key}", f"bad_{key}", f"{key} 必填")
        reject_invalid("kind" in body and body["kind"] not in ("inbound", "outbound"),
                       "/kind", "bad_kind", "kind 须为 inbound|outbound")
        profile = body.get("compat_profile", "qtrade-v1")
        reject_invalid(profile == "custom",
                       "/compat_profile", "profile_custom_removed", "compat_profile 的 'custom' 已被 R-13 删除,请用 'qtrade-v1'")
        if profile not in TEMPLATE_PROFILES_ALLOWED:
            raise invalid_field("/compat_profile", "bad_profile",
                                f"compat_profile 须为 {'|'.join(TEMPLATE_PROFILES_ALLOWED)}")
        fields = body.get("body_fields", [])
        reject_invalid(not isinstance(fields, list) or any(not isinstance(x, dict) or not x.get("key") for x in fields),
                       "/body_fields", "bad_body_fields", "body_fields 须为 [{key,label,order,required,empty}]")
        return profile, fields

    @app.get(f"{prefix}/settings/mail/templates")
    async def list_mail_templates(request: Request, kind: Optional[str] = None):
        """#103(列),级别 A。随包三份**内置模板是代码常量、不入表**(06 §3.1 末句),走 ``/templates/defaults``。"""
        _principal(request, "admin")
        sql = "SELECT * FROM mail_templates" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
        rows = [dict(r) for r in agent.store.con.execute(sql, (kind,) if kind else ())]
        return {"ok": True, "data": [_template_row_view(r) for r in rows]}

    @app.post(f"{prefix}/settings/mail/templates", status_code=201)
    async def create_mail_template(request: Request):
        """#103(建),级别 A。"""
        p, body = await read_authorized_json(request, _principal, "admin")
        profile, fields = _template_body(body, require_all=True)
        now = agent.clock()
        try:
            cur = agent.store.con.execute(
                "INSERT INTO mail_templates(name, kind, subject_pattern, body_fields_json, compat_profile, version, builtin, "
                "created_ms, updated_ms) VALUES (?,?,?,?,?,1,0,?,?)",
                (body["name"].strip(), body["kind"], body["subject_pattern"],
                 json.dumps(fields, ensure_ascii=False), profile, now, now))
        except Exception as e:
            if "UNIQUE" in str(e):
                raise invalid_field("/name", "name_taken", f"模板名已存在:{body['name']}")
            raise
        record_api_audit(agent, p, "settings.update", {"group": "mail_templates", "op": "create"}, now_ms=now)
        return {"ok": True, "data": _template_row_view(_template_or_404(agent, int(cur.lastrowid)))}

    @app.put(f"{prefix}/settings/mail/templates/{{tpl_id}}")
    async def put_mail_template(request: Request, tpl_id: int):
        """#103(改),级别 A:``version`` **必须递增**(不递增 → 400);内置模板不可改。"""
        p = _principal(request, "admin")
        row = _template_or_404(agent, tpl_id)
        if row["builtin"]:
            raise ApiError(409, "NOT_APPLICABLE", "内置模板不可改,请另存一份", reason="builtin_readonly")
        body = await request.json()
        profile, fields = _template_body(body, require_all=False)
        version = body.get("version")
        if not isinstance(version, int) or version <= int(row["version"]):
            raise invalid_field("/version", "version_not_increasing", f"version 必须递增(当前 {row['version']})")
        now = agent.clock()
        agent.store.con.execute(
            "UPDATE mail_templates SET name=?, kind=?, subject_pattern=?, body_fields_json=?, compat_profile=?, version=?, updated_ms=? "
            "WHERE id=?",
            (body.get("name", row["name"]), body.get("kind", row["kind"]), body.get("subject_pattern", row["subject_pattern"]),
             json.dumps(fields, ensure_ascii=False), profile, version, now, tpl_id))
        record_api_audit(agent, p, "settings.update", {"group": "mail_templates", "op": "put", "id": tpl_id}, now_ms=now)
        return {"ok": True, "data": _template_row_view(_template_or_404(agent, tpl_id))}

    @app.delete(f"{prefix}/settings/mail/templates/{{tpl_id}}")
    async def delete_mail_template(request: Request, tpl_id: int):
        """#103(删),级别 A:``builtin=1`` 或**被任一 `mail_routes` 引用** → 409。"""
        p = _principal(request, "admin")
        row = _template_or_404(agent, tpl_id)
        if row["builtin"]:
            raise ApiError(409, "NOT_APPLICABLE", "内置模板不可删", reason="builtin_readonly")
        used = agent.store.con.execute(
            "SELECT COUNT(*) FROM mail_routes WHERE outbound_template_id=? OR inbound_template_id=?", (tpl_id, tpl_id)).fetchone()[0]
        if used:
            raise ApiError(409, "RESOURCE_EXHAUSTED", f"模板被 {used} 条邮件路由引用,先改路由再删", reason="template_in_use",
                           extra={"routes": used})
        agent.store.con.execute("DELETE FROM mail_templates WHERE id=?", (tpl_id,))
        settings_audit(agent, p, "mail_templates", "delete", tpl_id)
        return {"ok": True, "deleted": True, "id": tpl_id}


def register_preview(app, prefix, agent, cfg, _principal):
    @app.get(f"{prefix}/settings/mail/templates/defaults")
    async def mail_templates_defaults(request: Request):
        """随包三份内置模板(06 §2.14.3;**代码常量、不入表**)。"""
        _principal(request, "admin")
        from ...mail.templates import DEFAULT_TEMPLATES
        return {"ok": True, "data": DEFAULT_TEMPLATES}

    @app.post(f"{prefix}/mail/templates/{{tpl_id}}/preview")
    async def mail_template_preview(request: Request, tpl_id: str):
        """#104,级别 R:用指定模板渲染一条消息(不入 ``mail_outbox``、不发送)。

        🔴 **路径带 `{id}`**(02 #104 逐字;联调交接第 2 节:此前实现成了无 id 的 `/mail/templates/preview`,
        控制台照 02 调必 404)。``{id}`` = ``mail_templates.id``,``"default"`` = 随包出站模板。
        入参二选一:``{sample_message_id}``(照 02,从库里取一条真消息组装上下文)或 ``{ctx}``(直接给 12 核心占位符的取值)。
        """
        p, body = await read_authorized_json(request, _principal, "read", _json_or_empty)
        tpl = cfg.mail.template_out
        stored_template = tpl_id not in ("default", "current")
        if stored_template:
            reject_invalid(not tpl_id.isdigit(), "/id", "bad_template_id", "模板 id 须为整数或 'default'")
            _template_or_404(agent, int(tpl_id))       # 存在性校验:不存在 → 404,不静默回退到随包模板
        ctx = body.get("ctx")
        warnings: list[str] = []
        if ctx is None:
            mid = body.get("sample_message_id")
            reject_invalid(not isinstance(mid, str) or not mid,
                           "/sample_message_id", "bad_sample", "须给 sample_message_id 或 ctx")
            view = message_view(visible_message(agent, p, mid))
            ctx = {"account_id": view["account_id"], "channel": view["channel"], "session": (view["session"] or {}).get("name") or "",
                   "session_id": (view["session"] or {}).get("id") or "", "sender": (view["sender"] or {}).get("name") or "",
                   "ts": view["ts"] or "", "text": view["text"] or "", "message_id": view["id"],
                   "ext_msg_id": view["ext_msg_id"] or "", "dir": view["dir"], "type": view["type"], "state": view["state"]}
        elif not isinstance(ctx, dict):
            raise invalid_field("/ctx", "bad_ctx", "ctx 须为对象(12 核心占位符的取值)")
        fields_used = sorted(ctx)
        if stored_template:
            warnings.append(f"本期渲染恒用随包出站模板({cfg.mail.template_out});表里的模板 id={tpl_id} 只做存在性校验")
        from ...mail.templates import render_message_mail
        rendered = render_message_mail(tpl, ctx)
        return {"ok": True, "id": tpl_id, "subject": rendered.subject, "body_text": rendered.body_text,
                "body_html": rendered.body_html, "fields_used": fields_used, "warnings": warnings}

    @app.get(f"{prefix}/settings/mail/routes")
    async def mail_routes_list(request: Request):
        """#105(GET 半),级别 A:路由 CRUD;``inbound.secret``/``outbound.secret`` 只写不读。"""
        _principal(request, "admin")
        mail = _mail_or_503(agent)
        status = {row["route_id"]: row for row in mail.status(include_disabled=True)}
        return {"ok": True, "data": [
            mail_route_row_view(r, status=(_mail_status_single(mail, status[str(r["id"])]) if str(r["id"]) in status else None))
            for r in mail.ms.routes_list()]}

    @app.put(f"{prefix}/settings/mail/routes")
    async def mail_routes_upsert(request: Request):
        """#105(PUT 半):按 ``(channel, account_id)`` upsert,写完 ``reload()`` 立即生效。"""
        _principal(request, "admin")
        mail = _mail_or_503(agent)
        body = await request.json()
        ch, aid = body.get("channel"), body.get("account_id")
        reject_invalid(ch is not None and ch not in ("qidian", "qq", "wechat"),
                       "/channel", "bad_channel", "channel 须为 qidian|qq|wechat 或 null(全局行)")
        _check_route_or_400(mail, ch, aid, body, pointer="")
        row_id = await _upsert_route_or_503(agent, mail, ch, aid, body)
        mail.reload()
        return {"ok": True, "id": str(row_id)}          # 与 GET 行 `id`、#56 `route_id` 同型(字符串)

# ------------------------------------------------------------------ 邮件路由写入(S-8:密钥只进 Vault,库里只落 `secret_ref`)
def _check_route_or_400(mail, channel: Optional[str], account_id: Optional[str], blob: dict[str, Any], *, pointer: str) -> None:
    try:
        check_route(mail.ms, channel=channel, account_id=account_id,
                    inbound=blob.get("inbound") or {}, outbound=blob.get("outbound") or {})
    except BadSecretRef as e:
        raise invalid_field(f"{pointer}/{e.side}/secret_ref", "bad_secret_ref", str(e))


async def _upsert_route_or_503(agent, mail, channel: Optional[str], account_id: Optional[str], blob: dict[str, Any]) -> int:
    """Vault 写不进 ⇒ 整个请求 503(与账号凭据同一口径 `NOT_READY`/`vault_unavailable`),库不落半截。"""
    try:
        return await upsert_route(mail.ms, agent.vault, channel=channel, account_id=account_id,
                                  inbound=blob.get("inbound") or {}, outbound=blob.get("outbound") or {},
                                  enabled=bool(blob.get("enabled", True)))
    except VaultUnavailable as e:
        raise ApiError(503, "NOT_READY", f"凭据保险库不可用({e.reason}),邮件路由未保存",
                       reason="vault_unavailable", retryable=True)

# ------------------------------------------------------------------ #88 / #89 的 mail 组(01 §2.7.10 的四块同构卡片)
MAIL_SCOPES = ("default", "qidian", "qq", "wechat")


def _mail_scope_view(channel: Optional[str], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """一块卡片 = 一条 ``mail_routes`` 行(全局行 = ``channel IS NULL``);``*_ref``/密码**只回引用不回值**(#88)。"""
    row = next((r for r in rows if (r["channel"] or None) == channel and r["account_id"] is None), None)
    inbound = strip_secrets(json.loads((row or {}).get("inbound_json") or "{}"))
    outbound = strip_secrets(json.loads((row or {}).get("outbound_json") or "{}"))
    return {"override": row is not None, "route_id": (row or {}).get("id"),
            "enabled": bool((row or {}).get("enabled", 1)), "inbound": inbound, "outbound": outbound}
