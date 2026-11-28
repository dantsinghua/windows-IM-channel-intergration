from __future__ import annotations
import json
from typing import Any, Optional
from ..api.auth import ApiError
from . import LOGIN_MODES, LOGIN_PHASE, _invalid, log
from ..ids import login_session_id as new_login_session_id
from ..vault_client import VaultUnavailable, credential_ref, vault_name

class AccountLogin:
    # ------------------------------------------------------------------ #12 人发起登录 / #13 #14 凭据 / #15 prompt / #16b 取消
    async def login(self, id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        """#12:人发起登录(D-2:唯一的重登入口;05 §2.2.7 「不保存」路径提交密码);``202 {state:'logging_in', login_session_id}``。"""
        row = self.get(id)
        if row["state"] == "logging_in" or self.busy(id):
            raise ApiError(409, "NOT_APPLICABLE", "已有登录尝试在进行", reason="busy", extra={"current_login_session_id": self._current_ls.get(id, "")})
        if row["state"] in ("running", "degraded"):
            raise ApiError(409, "NOT_APPLICABLE", "账号已登录", reason="already_running")
        if row["state"] != "login_required":
            raise ApiError(409, "NOT_APPLICABLE", f"当前状态 {row['state']} 不可登录,请先 start", reason="bad_state")
        if row["channel"] == "qq":
            if body.get("mode", "qrcode") != "qrcode":
                raise ApiError(400, "INVALID_ARGS", "QQ 仅支持扫码登录", reason="bad_login_mode")
            ls = new_login_session_id()
            self._qq_attempts.pop(id, None)
            self._prompts.pop(id, None)
            self.transition(id, "logging_in", login_session_id=ls)
            self._spawn(id, self._qq_relogin(id, ls))
            return self._login_started(id, actor, ls, "logging_in", mode="qrcode")
        if row["channel"] == "wechat":
            # 🔴 微信 PC 没有账密登录(00 §354):「人发起登录」= 重跑取钥流(WechatLoginFlow),绝不进 _run_login/WAIT_PASSWORD。
            # 此前缺这个分支,微信号落进企点通用账密流、login_fn 返回 None ⇒ 被错判成 WAIT_PASSWORD「请在画面完成登录」。
            ls = new_login_session_id()
            self._spawn(id, self._wechat_start(id))
            return self._login_started(id, actor, ls, "starting", mode="wechat_keytry")
        mode = body.get("mode") or row["login_mode"]
        if mode not in LOGIN_MODES:
            raise _invalid("mode 须为 password|qrcode|manual", "bad_login_mode", "/mode")
        secret = body.get("secret")
        remember = bool(body.get("remember", False))                            # #12:remember 默认 false
        if secret is not None and not isinstance(secret, str):
            raise _invalid("secret 须为字符串", "bad_secret", "/secret")
        cols: dict[str, Any] = {}
        if body.get("account"):
            ident = dict(json.loads(row.get("identity_json") or "{}") or {})
            ident["login_account"] = str(body["account"])
            cols["settings_json"] = row.get("settings_json") or "{}"            # 占位,下面用 patch 单独写 identity
            self._store.con.execute("UPDATE accounts SET identity_json=?, updated_ms=? WHERE id=?", (json.dumps(ident, ensure_ascii=False), self._clock(), id))
            cols.pop("settings_json")
        ls = new_login_session_id()
        if secret and remember:                                                 # 再次勾「保存到保险库」
            ref = credential_ref(id)
            try:
                await self._vault.put(vault_name(ref), secret, scope="account")
                self._store.patch_account(id, credential_ref=ref, remember=True, now_ms=self._clock())
            except VaultUnavailable as e:
                log.warning("Vault 不可用(%s),本次登录不保存凭据", e.reason)
        if mode == "password" and not secret:
            if row["remember"] and row.get("credential_ref"):
                try:
                    secret = await self._vault.read(vault_name(row["credential_ref"]), trace_id=ls)
                except VaultUnavailable as e:
                    self.transition(id, "error", state_code="VAULT_UNAVAILABLE", state_reason=f"凭据保险库不可用({e.reason}),登录不进行", login_session_id=ls)
                    raise ApiError(503, "NOT_READY", "凭据保险库不可用,登录不进行", reason="vault_unavailable", retryable=True)
            if not secret:
                # 05 §2.5.4 / §2.2.7(R6-57 取代 R6-56 ① 的 400):Vault 无条目 ⇒ login_required(WAIT_PASSWORD),等人在卡片输入,不调执行层
                self.transition(id, "login_required", state_code="WAIT_PASSWORD", state_reason="无保存的凭据,请输入密码登录", login_session_id=ls,
                                prompt={"kind": "WAIT_PASSWORD", "text": "请输入密码登录(可勾选保存到保险库)"})
                self._audit(actor=actor, action="account.login", account_id=id,
                    detail={"mode": mode, "remember": remember, "login_session_id": ls, "outcome": "WAIT_PASSWORD"},
                    now_ms=self._clock())
                return {"state": "login_required", "state_code": "WAIT_PASSWORD", "login_session_id": ls}
        row = self._store.get_account_full(id)
        self.transition(id, "logging_in", login_session_id=ls)
        self._spawn(id, self._run_login(id, row, secret, ls))
        secret = None
        return self._login_started(id, actor, ls, "logging_in", mode=mode, remember=remember)

    async def set_credential(self, id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        """#13:只写 Vault 与 credential_ref,不登录;响应不回显。"""
        row = self.get(id)
        secret = body.get("secret")
        if not isinstance(secret, str) or not secret:
            raise _invalid("secret 必填", "secret_required", "/secret")
        ref = credential_ref(id)
        try:
            await self._vault.put(vault_name(ref), secret, scope="account")
        except VaultUnavailable as e:
            raise ApiError(503, "NOT_READY", f"凭据保险库不可用({e.reason})", reason="vault_unavailable", retryable=True)
        finally:
            secret = None
        if body.get("account"):
            ident = dict(json.loads(row.get("identity_json") or "{}") or {})
            ident["login_account"] = str(body["account"])
            self._store.con.execute("UPDATE accounts SET identity_json=?, updated_ms=? WHERE id=?", (json.dumps(ident, ensure_ascii=False), self._clock(), id))
        self._store.upsert_runtime(id, kind=self._store.RUNTIME_KIND[row["channel"]], suspect_credential=0, now_ms=self._clock())
        return self._store.patch_account(id, credential_ref=ref, remember=True, now_ms=self._clock())

    async def delete_credential(self, id: str, *, actor: str) -> dict[str, Any]:
        """#14:删 Vault 条目,remember=0、credential_ref=NULL。"""
        row = self.get(id)
        if row.get("credential_ref"):
            try:
                await self._vault.delete(vault_name(row["credential_ref"]))
            except VaultUnavailable as e:
                raise ApiError(503, "NOT_READY", f"凭据保险库不可用({e.reason})", reason="vault_unavailable", retryable=True)
        return self._store.patch_account(id, credential_ref=None, remember=False, now_ms=self._clock())

    def prompt(self, id: str, login_session_id: Optional[str] = None) -> dict[str, Any]:
        """#15:当前等人的提示,与 ``account_state.payload.prompt`` 同一对象;无等待 ``{kind:null}``。"""
        row = self.get(id)
        p = self._prompts.get(id)
        if row["state"] not in LOGIN_PHASE or p is None:
            return {"kind": None}
        if login_session_id and login_session_id != p["login_session_id"]:
            return {"kind": None}                                               # 那一次尝试已结束
        out = dict(p["prompt"])
        out.setdefault("kind", row.get("state_code"))
        out["login_session_id"] = p["login_session_id"]
        return out

    async def refresh_prompt(self, id: str, login_session_id: Optional[str] = None) -> dict[str, Any]:
        row = self.get(id)
        if row["channel"] != "qq":
            return self.prompt(id, login_session_id)
        attempt = self._qq_attempts.get(id)
        if attempt is None and row["state"] == "login_required" and (row.get("state_code") or "") == "WAIT_QRCODE":
            # 进程重启后内存里的扫码尝试没了,但人还停在扫码页。沿用调用方带来的会话号,直接读 NapCat 已写下的二维码。
            ls = login_session_id or self._current_ls.get(id) or new_login_session_id()
            attempt = self._new_qq_attempt(id, ls)
            self._current_ls[id] = ls
        if (attempt is None or (login_session_id and login_session_id != attempt["session"])
                or not self._qq_attempt_current(id, attempt) or row["state"] != "login_required"):
            return {"kind": None}
        await self._qq_refresh(id, attempt, refresh=True)
        if not self._qq_attempt_current(id, attempt):
            return {"kind": None}
        return self.prompt(id, attempt["session"])

    async def _login_phase(self, id: str, row: dict[str, Any]) -> None:
        """05 §2.1.1 ⑨~⑪:序列不跳段(00 §8.1),先 login_required 再 logging_in;保存了凭据(人预先授权的启动,05 §2.0)才自动取用。"""
        ls = new_login_session_id()
        self.transition(id, "login_required", state_code="WAIT_PASSWORD", login_session_id=ls,
                        prompt={"kind": "WAIT_PASSWORD", "text": "请在画面完成登录"})
        if not (row["remember"] and row.get("credential_ref")):
            return                                                               # 不保存凭据:等人(05 §2.2.7)
        try:
            secret = await self._vault.read(vault_name(row["credential_ref"]), trace_id=ls)
        except VaultUnavailable as e:
            self.transition(id, "error", state_code="VAULT_UNAVAILABLE", state_reason=f"凭据保险库不可用({e.reason}),登录不进行", login_session_id=ls)
            return
        if secret is None:
            self.transition(id, "login_required", state_code="WAIT_PASSWORD", state_reason="Vault 无该账号凭据", login_session_id=ls,
                            prompt={"kind": "WAIT_PASSWORD", "text": "凭据缺失,请在画面输入"})
            return
        await self._run_login(id, row, secret, ls)

    # ------------------------------------------------------------------ 执行层 → 本服务的回填通道(05 §2.1.1 ⑪a / 02 §2.2.3)
    def note_self_uid(self, account_id: str, self_uid: str) -> None:
        """登录执行层读到 ``self_uid`` 时调这里(``QidianUi.login_fn(on_self_uid=…)``)。

        05 §2.1.1 ⑪a:企点 ``self_uid`` = 登录 uin 纯数字。**本方法不自己写库** —— 值先记在内存,
        由 ``_run_login`` 判定 ``running`` 时随同一次 ``transition`` 落库(状态与身份列同一个事务,
        避免「回填成功但状态没进 running」的半截态)。

        🔴 **换号(同一 ``qdNN`` 先后登录了不同 uin)**:本步**只回填新值**,不做任何破坏性动作 ——
        识别换号与「删该账号全部 ``qidian_rowid:*`` 水位 + 重做首次 bootstrap + 记 ``qidian.rebootstrap``
        审计」由 06 §2.9.5 ③ 在下一个全量轮做(R6-50/R6-40,已实现于 ``adapters/qidian/poll.py``)。
        """
        if not self_uid:
            return
        row = self._store.get_account_full(account_id)
        old = (row or {}).get("self_uid")
        if old and old != self_uid:
            log.warning("账号 %s 的 self_uid 变了(%s → %s):本步只回填,换号处置由 06 §2.9.5 ③ 的全量轮做",
                        account_id, old, self_uid)
        self._pending_self_uid[account_id] = self_uid

    def note_default_profile(self, account_id: str, app_version: Optional[str] = None) -> None:
        """企点定位 profile 落到 ``default.yaml`` 时调这里(``QidianUi(on_default_profile=…)``)。

        02 §2.2.3:没有对应企点版本的专用 profile ⇒ 用 ``default.yaml`` 且账号 ``degraded(state_code=UI_UNEXPECTED)``。
        🔴 **只能从 ``running``/``degraded`` 迁入**(00 §8.1 只允许 ``running → degraded``)——发送路径调到这里时
        账号已 ``running``,直接迁;登录路径调到这里时还在 ``logging_in``,**不许跳段**,记下来等 ``running`` 之后再迁。
        """
        reason = f"企点定位表无 {app_version or '本'} 版本的 profile,已退到 default.yaml"
        row = self._store.get_account_full(account_id)
        state = (row or {}).get("state")
        if state == "degraded":
            return
        if state == "running":
            self.transition(account_id, "degraded", state_code="UI_UNEXPECTED", state_reason=reason)
            return
        self._pending_ui_degraded[account_id] = app_version

    @staticmethod
    def _login_account(row: dict[str, Any]) -> Optional[str]:
        try:
            return (json.loads(row.get("identity_json") or "{}") or {}).get("login_account")
        except ValueError:
            return None

    async def _run_login(self, id: str, row: dict[str, Any], secret: Optional[str], ls: str) -> None:
        """05 §2.1.1 ⑩⑪:``logging_in`` → 登录执行层判定(可注入 ``login_fn``;未接 ⇒ 回 ``login_required`` 等人)。密码用完置零、不落库、不进事件。"""
        if self._store.get_account_full(id)["state"] != "logging_in":
            self.transition(id, "logging_in", login_session_id=ls)
        try:
            result = await self._login_fn(row, self._login_account(row), secret)
        except Exception as e:
            log.exception("登录执行层异常 account=%s: %s", id, e)
            result = None
        finally:
            secret = None                                                       # 密码用完置零
        if result == "running":
            uid = self._pending_self_uid.pop(id, None)
            self._login_succeeded(id, ls, uid)
        elif result == "bad_credential":
            if row.get("credential_ref"):
                try:
                    await self._vault.flag(vault_name(row["credential_ref"]), suspect=True)      # 05 §2.1.1 ⑪c:凭据来自 Vault 则标 suspect
                except VaultUnavailable:
                    pass
                self._store.upsert_runtime(id, kind=self._store.RUNTIME_KIND[row["channel"]], suspect_credential=1, now_ms=self._clock())
            self.transition(id, "error", state_code="BAD_CREDENTIAL", state_reason="账号或密码错误", login_session_id=ls)
        elif isinstance(result, str) and result.startswith("WAIT_"):
            self.transition(id, "login_required", state_code=result, login_session_id=ls, prompt={"kind": result, "text": "等待人在画面完成验证"})
        elif row["channel"] == "wechat":
            # 🔴 微信没有账密登录(00 §354):走到 else 是执行层/环境异常,判 degraded(KEY_FAIL) 让用户走取钥重试,绝不设 WAIT_PASSWORD
            self.transition(id, "degraded", state_code="KEY_FAIL", state_reason="微信登录执行层未就绪,请重试取钥", login_session_id=ls)
        else:
            self.transition(id, "login_required", state_code="WAIT_PASSWORD", state_reason="登录执行层未接入", login_session_id=ls,
                            prompt={"kind": "WAIT_PASSWORD", "text": "请在画面完成登录"})
        if result != "running":                 # 没进 running 的这一轮,回填值不许留到下一次尝试(下轮重新读)
            self._pending_self_uid.pop(id, None)
            self._pending_ui_degraded.pop(id, None)

    def _login_succeeded(self, id: str, ls: str, uid: Optional[str]) -> None:
        self.transition(id, "running", state_code=None, login_session_id=ls, **({"self_uid": uid} if uid else {}))
        if id in self._pending_ui_degraded:                                  # 02 §2.2.3:落 default profile ⇒ degraded(UI_UNEXPECTED)
            ver = self._pending_ui_degraded.pop(id)
            self.transition(id, "degraded", state_code="UI_UNEXPECTED",
                            state_reason=f"企点定位表无 {ver or '本'} 版本的 profile,已退到 default.yaml")

    def _note_login_probe_health(self, id: str, reason: str, stage: str, *, recovered: bool = False) -> None:
        """只记录固定失败类别/阶段；相同故障去重，完整身份观察成功才记录恢复。"""
        if reason in ("login_probe_unavailable", "profile_unavailable", "self_uid_unavailable"):
            if stage not in ("profile", "foreground", "ui", "activity_structure", "identity", "foreground_recheck"):
                stage = "observation"
            failure = (reason, stage)
            if self._manual_login_probe_failures.get(id) != failure:
                self._manual_login_probe_failures[id] = failure
                log.warning("企点手工登录只读观察失败 account=%s reason=%s stage=%s", id, reason, stage)
        elif recovered and self._manual_login_probe_failures.pop(id, None) is not None:
            log.info("企点手工登录只读观察恢复 account=%s status=recovered", id)

    def _login_started(self, id, actor, ls, state, **detail):
        self._audit(actor=actor, action="account.login", account_id=id,
                    detail={**detail, "login_session_id": ls}, now_ms=self._clock())
        return {"state": state, "login_session_id": ls}

    async def login_cancel(self, id: str, login_session_id: Optional[str] = None, *, actor: str) -> dict[str, Any]:
        """#16b:取消一次登录尝试 / 释放微信槽位 pending;带 id 只取消指定那次,不等 ⇒ 幂等 no-op ``{cancelled:false, stale:true, current_login_session_id}``。"""
        row = self.get(id)
        now = self._clock()
        if row["channel"] == "wechat":
            win = self._store.pool_get("windows")
            cur = win["slot_pending_login_session_id"] if win and win["slot_pending"] == id else ""
            if not cur or (login_session_id is not None and login_session_id != cur):
                return {"cancelled": False, "stale": True, "current_login_session_id": cur}
            key = None
            if self._wechat_slot is not None and self._wechat_slot._client is not None:
                key = self._remember_wechat_cancellation(id, cur)
            await self._cancel_account_task(id)                                    # 取消在跑的登录流,免得它继续续期 pending
            receipt = {}
            if self._wechat_slot is not None:
                if self._wechat_slot._client is not None:
                    receipt = await self._wechat_slot._client.login_cancel(login_session_id=cur)
                    if receipt.get("handoff_acked") is not False:
                        self._forget_wechat_cancellation(key)
                released = await self._wechat_slot.release_pending(
                    id, reason="user_cancel", actor=actor, login_session_id=cur)
            else:
                with self._store._tx() as con:
                    released = con.execute(
                        "UPDATE resource_pools SET slot_pending='', slot_pending_expires_ms=NULL, "
                        "slot_pending_login_session_id='', updated_ms=? "
                        "WHERE pool='windows' AND slot_pending=? AND slot_pending_login_session_id=?",
                        (now, id, cur)).rowcount
                if released:
                    self._audit(actor=actor, action="slot_pending_cancelled", account_id=id,
                        detail={"login_session_id": cur}, now_ms=now)
            # 回收可能等待 I/O；期间产生的新预约/holder 不能被旧取消迁移为 stopped。
            current = self._store.pool_get("windows") or {}
            if released and not current.get("slot_pending") and not current.get("slot_holder"):
                self.transition(id, "stopped", login_session_id=cur, desired_state="stopped")
            out = {"cancelled": True, "stale": False}
            if receipt.get("cleanup_pending"):
                out["cleanup_pending"] = True
            return out
        cur = self._current_ls.get(id, "") if row["state"] in LOGIN_PHASE else ""
        if not cur:
            raise ApiError(409, "NOT_APPLICABLE", "当前没有进行中的登录尝试", reason="no_login_in_progress")
        if login_session_id is not None and login_session_id != cur:
            return {"cancelled": False, "stale": True, "current_login_session_id": cur}
        if row["channel"] == "qq":
            self._qq_attempts.pop(id, None)                            # 先使所有在途 QR/身份观察失效
            self._current_ls.pop(id, None)
        await self._cancel_account_task(id)
        code = "WAIT_QRCODE" if row["channel"] == "qq" else "WAIT_PASSWORD"
        self.transition(id, "login_required", state_code=code, state_reason="登录尝试已取消", login_session_id=cur,
                        prompt={"kind": code, "text": "请点「登录」重新登录"})
        self._current_ls.pop(id, None)                                          # 那一次尝试结束;下次 login 是新的 id
        self._prompts[id]["login_session_id"] = ""
        self._audit(actor=actor, action="account.login_cancel", account_id=id, detail={"login_session_id": cur},
            now_ms=now)
        return {"cancelled": True, "stale": False}

    def _remember_wechat_cancellation(self, account_id: str, attempt: str) -> str:
        import hashlib
        key = "wechat.cancel.v1." + hashlib.sha256((account_id + "\0" + attempt).encode()).hexdigest()
        if self._store.settings_get(key) is None:
            self._store.settings_set(key, {"account_id": account_id, "login_session_id": attempt},
                                     actor="system:wechat_cancel")
        return key

    def _forget_wechat_cancellation(self, key: str) -> None:
        with self._store._tx() as con:
            con.execute("DELETE FROM settings WHERE key=?", (key,))
