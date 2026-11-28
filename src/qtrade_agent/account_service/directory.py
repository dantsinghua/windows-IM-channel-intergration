from __future__ import annotations
import json
from typing import Any, Optional
from ..api.auth import ApiError
from . import LOGIN_MODES, _capture_settings, _invalid, log, BATCH_ACTIONS, SETTINGS_KEYS
from ..vault_client import VaultUnavailable, credential_ref, vault_name

class AccountDirectory:
    # ------------------------------------------------------------------ #2 新增
    async def create(self, body: dict[str, Any], *, actor: str, pool_check: bool = True) -> dict[str, Any]:
        """``pool_check=False`` 只给 #18 ``switch_new`` 用:切换的语义就是「槽位被占着也要新建一个号去顶」,
        ``can_add('wechat')`` 在 holder/pending 非空时必然拒绝,先建行再走 switch 才是 05 §2.4.5 的顺序。
        内存水位 critical 的阻断(E-19)**不跳过**。"""
        channel = body.get("channel")
        if channel not in ("qidian", "qq", "wechat"):
            raise _invalid("channel 须为 qidian|qq|wechat", "bad_channel", "/channel")
        label = body.get("label")
        if not isinstance(label, str) or not label.strip():
            raise _invalid("label 不能为空", "bad_label", "/label")
        login = body.get("login") or {}
        mode = login.get("mode") or ("qrcode" if channel != "qidian" else "password")
        if mode not in LOGIN_MODES:
            raise _invalid("login.mode 须为 password|qrcode|manual", "bad_login_mode", "/login/mode")
        quota_mb = body.get("quota_mb")
        if quota_mb is None:
            quota_mb = self._pool.quota(channel)              # 创建时从 resource_pools.quota_json 拷贝
        if not isinstance(quota_mb, int) or quota_mb <= 0:
            raise _invalid("quota_mb 须为正整数", "bad_quota", "/quota_mb")
        # 内存水位 critical(E-19):新增一律 409 mem_pressure + LRU 建议停用名单
        self._raise_if_mem_pressure()
        # 资源预检(05 §2.1.1 ①):不足 409 + alternatives;微信槽位被占 409 + hint_actions
        if pool_check:
            self._require_capacity(channel)
        remember = bool(login.get("remember", False))       # R4-6:默认不存
        secret = login.get("secret")
        capture_text = body.get("capture_text")
        identity = dict(body.get("identity") or {})
        if login.get("account"):
            identity["login_account"] = str(login["account"])   # 登录账号名不是秘密,随 identity 落库;密码只进 Vault
        row = self._store.create_account(channel=channel, label=label.strip(), login_mode=mode, quota_mb=quota_mb, remember=remember and bool(secret),
                                         capture_text=capture_text if isinstance(capture_text, bool) else None, identity=identity, now_ms=self._clock())
        aid, seq = row["id"], int(row["seq"])
        ports = self._runtime.port_plan(channel, seq)
        rt_kind = self._store.RUNTIME_KIND[channel]
        cols: dict[str, Any] = {"container_name": f"qtrade-{aid}" if channel != "wechat" else None,
                                "data_dir": self._runtime.data_dir(aid) if channel != "wechat" else None}
        if channel == "qidian":
            cols.update({"adb_port": ports["adb"], "stream_port": ports["stream"], "frida_port": ports["frida"], "adb_serial": ports["adb_serial"],
                         "mem_limit_mb": self.cfg.runtime.qidian_mem_limit_mb})
        elif channel == "qq":
            cols.update({"ws_port": ports["ws"], "http_port": ports["http"], "webui_port": ports["webui"], "mem_limit_mb": self.cfg.runtime.qq_mem_limit_mb})
        self._store.upsert_runtime(aid, kind=rt_kind, now_ms=self._clock(), **cols)
        # 凭据:secret 只在此一次传输,写 Vault 后丢弃(#2);remember=false 不落 Vault
        if secret and remember:
            ref = credential_ref(aid)
            try:
                await self._vault.put(vault_name(ref), str(secret), scope="account")
                self._store.patch_account(aid, credential_ref=ref, remember=True, now_ms=self._clock())
            except VaultUnavailable as e:
                log.warning("Vault 不可用(%s),账号 %s 已建但凭据未保存(remember 置 0)", e.reason, aid)
                self._store.patch_account(aid, remember=False, now_ms=self._clock())
        secret = None
        row = self._store.get_account_full(aid)
        payload = self.view(row) | {"state_before": None, "login_session_id": "", "prompt": None}
        self._events.emit("account_state", payload=payload, account_id=aid, channel=channel, now_ms=self._clock())
        self._audit(actor=actor, action="account.create", account_id=aid,
            detail={"channel": channel, "seq": seq, "quota_mb": quota_mb, "remember": bool(row["remember"])},
            now_ms=self._clock())
        return row

    def _require_capacity(self, channel: str, **options) -> None:
        ok, reason, alts = self._pool.can_add(channel, **options)
        if not ok:
            self._raise_exhausted(channel, reason, alts, **options)

    def _raise_if_mem_pressure(self) -> None:
        if self.pressure is not None and self.pressure.blocked():
            lru = self.pressure.lru_suggest()
            raise ApiError(409, "RESOURCE_EXHAUSTED", f"整机可用内存 {self.pressure.avail_mb} MB 低于 critical 水位,已暂停新增与自动恢复",
                           reason="mem_pressure", extra={"alternatives": lru, "avail_mb": self.pressure.avail_mb, "hint_actions": ["open_res"]})

    def _raise_exhausted(self, channel: str, reason: str, alts: list[dict[str, Any]], *, exclude_account_id: Optional[str] = None) -> None:
        free = self._pool.free_mb(exclude_account_id=exclude_account_id)
        if channel == "wechat":
            if reason == "slot_held":
                holder = alts[0]["holder"] if alts else ""
                raise ApiError(409, "RESOURCE_EXHAUSTED", f"微信槽位被 {holder} 占用,请用切换", reason=reason,
                               extra={"hint_actions": ["wechat_switch"], "alternatives": alts})
            if reason == "winagent_offline":
                raise ApiError(503, "NOT_READY", "WinAgent 离线,微信不可用", reason=reason, retryable=True)
            raise ApiError(409, "RESOURCE_EXHAUSTED", f"微信不可新增:{reason}", reason=reason, extra={"alternatives": alts})
        raise ApiError(409, "RESOURCE_EXHAUSTED", f"资源不足,无法新增 {channel}(剩余 {free} MB,需 {self._pool.quota(channel)} MB)",
                       reason=reason, extra={"alternatives": alts, "free_mb": free, "need_mb": self._pool.quota(channel)})
    # ------------------------------------------------------------------ #4 PATCH
    PATCH_KEYS = ("label", "quota_mb", "capture_text", "retention_days", "media_policy", "login")

    async def patch(self, id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        row = self.get(id)
        bad = [k for k in body if k not in self.PATCH_KEYS]
        if bad or "enabled" in body:
            raise ApiError(400, "INVALID_ARGS", f"不可 PATCH 的字段:{bad or ['enabled']}(enabled 走 #5/#6,C-40)", reason="bad_field",
                           extra={"details": [{"pointer": f"/{k}"} for k in (bad or ["enabled"])]})
        cols: dict[str, Any] = {}
        if "label" in body:
            if not isinstance(body["label"], str) or not body["label"].strip():
                raise _invalid("label 不能为空", "bad_label", "/label")
            cols["label"] = body["label"].strip()
        if "quota_mb" in body:
            q = body["quota_mb"]
            if not isinstance(q, int) or q <= 0:
                raise _invalid("quota_mb 须为正整数", "bad_quota", "/quota_mb")
            delta = q - int(row["quota_mb"])
            counted = row["host"] == "wsl" and row["enabled"] and row["state"] not in ("stopped", "disabled", "error")
            if delta > 0 and counted and self._pool.free_mb() < delta:
                raise ApiError(409, "RESOURCE_EXHAUSTED", f"配额上调 {delta} MB 超出剩余 {self._pool.free_mb()} MB", reason="wsl_budget",
                               extra={"alternatives": [], "free_mb": self._pool.free_mb(), "need_mb": delta})
            if row["host"] == "wsl" and q > self._pool.wsl_budget():
                raise ApiError(409, "RESOURCE_EXHAUSTED", f"quota_mb 超过 WSL 预算 {self._pool.wsl_budget()} MB", reason="wsl_budget",
                               extra={"alternatives": [], "free_mb": self._pool.free_mb(), "need_mb": q})
            cols["quota_mb"] = q
        _capture_settings(body, cols)
        if "media_policy" in body:
            v = body["media_policy"]
            if v is not None and not isinstance(v, dict):
                raise _invalid("media_policy 须为对象", "bad_media_policy", "/media_policy")
            cols["media_policy_json"] = None if v is None else json.dumps(v, ensure_ascii=False)
        if "login" in body:
            lg = body["login"] or {}
            if "remember" in lg:
                cols["remember"] = bool(lg["remember"])
                if not lg["remember"] and row.get("credential_ref"):
                    try:
                        await self._vault.delete(vault_name(row["credential_ref"]))
                    except VaultUnavailable:
                        pass
                    cols["credential_ref"] = None
        if cols:
            row = self._store.patch_account(id, now_ms=self._clock(), **cols)
        return row

    # ------------------------------------------------------------------ #20 能力矩阵 / #22 账号级设置 / #23 批量
    def capabilities_of(self, id: str) -> dict[str, Any]:
        """#20:``{capabilities:[…], matrix:{op:'supported|unsupported|not_applicable'}}``(该账号当前实际可用):目录里通道不支持 ⇒ unsupported;
        写类在非 running/degraded ⇒ not_applicable;读类恒 supported(登录阶段 get_state/screenshot 照常,00 §8.1)。"""
        row = self.get(id)
        ch, state = row["channel"], row["state"]
        matrix: dict[str, str] = {}
        for op, cap in self._caps_by_op.items():
            sup = (cap.get("channels") or {}).get(ch, "unsupported")
            if sup != "supported":
                matrix[op] = sup if sup in ("unsupported", "not_applicable") else "unsupported"
            else:
                allowed = cap.get("kind") == "read" or state in ("running", "degraded")
                matrix[op] = "supported" if allowed else "not_applicable"
        return {"capabilities": sorted(op for op, v in matrix.items() if v == "supported"), "matrix": matrix}

    async def patch_settings(self, id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        """#22:05 §2.5.5 键子集;``auto_recover/capture_text/retention_days`` 落各自列,其余留 ``settings_json``;``retention_days > 30 → 400``(E-18);
        ``mail_route_id`` 须指向 ``mail_routes`` 中同账号或同通道的行否则 400;立即生效。"""
        row = self.get(id)
        bad = [k for k in body if k not in SETTINGS_KEYS]
        if bad:
            raise ApiError(400, "INVALID_ARGS", f"不可设置的键:{bad}", reason="bad_field", extra={"details": [{"pointer": f"/{k}"} for k in bad]})
        cols: dict[str, Any] = {}
        try:
            settings = json.loads(row.get("settings_json") or "{}") or {}
        except ValueError:
            settings = {}
        if "auto_recover" in body:
            if not isinstance(body["auto_recover"], bool):
                raise _invalid("auto_recover 须为 bool", "bad_auto_recover", "/auto_recover")
            cols["auto_recover"] = body["auto_recover"]
        _capture_settings(body, cols)
        if "mail_route_id" in body:
            v = body["mail_route_id"]
            if v is not None:
                if not isinstance(v, int):
                    raise _invalid("mail_route_id 须为整数或 null", "bad_mail_route", "/mail_route_id")
                r = self._store.con.execute("SELECT channel, account_id FROM mail_routes WHERE id=?", (v,)).fetchone()
                if r is None or r["channel"] != row["channel"] or (r["account_id"] is not None and r["account_id"] != id):
                    raise _invalid("mail_route_id 须指向 mail_routes 中同账号或同通道的路由行(E-5)", "mail_route_mismatch", "/mail_route_id")
            settings["mail_route_id"] = v
        if "auto_stop_on_pressure" in body:
            if not isinstance(body["auto_stop_on_pressure"], bool):
                raise _invalid("auto_stop_on_pressure 须为 bool", "bad_auto_stop", "/auto_stop_on_pressure")
            settings["auto_stop_on_pressure"] = body["auto_stop_on_pressure"]
        if "send" in body:
            s = body["send"]
            if not isinstance(s, dict) or any(k not in ("min_interval_ms", "jitter_ms", "max_per_minute") or not isinstance(x, int) or x < 0 for k, x in s.items()):
                raise _invalid("send 须为 {min_interval_ms?, jitter_ms?, max_per_minute?} 非负整数", "bad_send", "/send")
            settings["send"] = {**(settings.get("send") or {}), **s}
        if "sessions" in body:
            s = body["sessions"]
            if not isinstance(s, dict) or not isinstance(s.get("allowlist"), list) or not all(isinstance(x, str) and x for x in s["allowlist"]):
                raise _invalid("sessions.allowlist 须为非空字符串数组(可含 \"*\")", "bad_allowlist", "/sessions/allowlist")
            settings["sessions"] = {"allowlist": list(s["allowlist"])}
        if "gates" in body:
            g = body["gates"]
            if not isinstance(g, dict) or not isinstance(g.get("custom"), list) or not all(isinstance(x, str) for x in g["custom"]):
                raise _invalid("gates.custom 须为字符串数组", "bad_gates", "/gates/custom")
            settings["gates"] = {"custom": list(g["custom"])}
        cols["settings_json"] = json.dumps(settings, ensure_ascii=False)
        row = self._store.patch_account(id, now_ms=self._clock(), **cols)
        self._audit(actor=actor, action="settings.update", account_id=id, detail={"keys": sorted(body.keys())},
            now_ms=self._clock())
        return row

    async def batch(self, body: dict[str, Any], *, actor: str) -> dict[str, dict[str, Any]]:
        """#23:显式列 id(不接受 ``*``),内部串行,任一失败不回滚其它;``{results:{id:{ok, code}}}``。"""
        ids, action = body.get("ids"), body.get("action")
        if not isinstance(ids, list) or not ids or any(not isinstance(x, str) for x in ids) or "*" in ids:
            raise _invalid("ids 须为显式账号 id 数组,不接受 \"*\"", "bad_ids", "/ids")
        if action not in BATCH_ACTIONS:
            raise _invalid(f"action 须为 {'|'.join(BATCH_ACTIONS)}", "bad_action", "/action")
        results: dict[str, dict[str, Any]] = {}
        for aid in ids:
            try:
                fn = getattr(self, action)
                if action == "disable":
                    await fn(aid, graceful=True, actor=actor)
                else:
                    await fn(aid, actor=actor)
                if action in ("start", "stop", "restart"):
                    await self.wait_idle(aid)                                   # 批量内部仍串行(05 §2.5.2)
                results[aid] = {"ok": True, "code": "OK"}
            except ApiError as e:
                results[aid] = {"ok": False, "code": e.code, "reason": e.reason}
            except Exception as e:                                              # 单个失败不影响其它
                results[aid] = {"ok": False, "code": "INTERNAL", "reason": str(e)}
        return {"results": results}
