from __future__ import annotations
import asyncio
import json
from typing import Any, Optional
from ..api.auth import ApiError
from . import log, LOGIN_PHASE
import base64
import time
from ..adapters.base import Account
from ..adapters.qq.login import QR_LIFETIME_MS, QR_REFRESH_MS, valid_png
from ..events import iso8601
from ..ids import login_session_id as new_login_session_id, ulid

class QQAccountSession:

    async def _qq_complete(self, id: str, attempt: dict[str, Any], info: dict[str, Any]) -> None:
        if not self._qq_attempt_current(id, attempt):
            return
        row = self.get(id)
        expected = str(json.loads(row.get("identity_json") or "{}").get("qq_uin") or "")
        uid = str(info["user_id"])
        if expected and expected != uid:
            self._qq_attempts.pop(id, None)
            self.transition(id, "error", state_code="BAD_CREDENTIAL", state_reason="扫码登录的 QQ 号与指定账号不一致")
            return
        ls = attempt["session"]
        self._prompts.pop(id, None)
        self.transition(id, "logging_in", login_session_id=ls)
        try:
            # 扫码已经在当前容器里完成。拆掉重建会让健康检查看到空档并报「容器不存在」，
            # 登录态也来不及落盘。这次直接进入 running，不碰容器。
            self._store.con.execute("UPDATE accounts SET self_nick=?, updated_ms=? WHERE id=?",
                                    (str(info.get("nickname") or ""), self._clock(), id))
            self.transition(id, "running", state_code=None, login_session_id=ls, self_uid=uid)
            session = self._adapters["qq"].session_of(id)
            if session is not None:
                session.acct.self_uid = uid
                session.acct.self_nick = str(info.get("nickname") or "")
                session.acct.state = "running"
                session.acct.extra.pop("login_pending", None)
            self._store.upsert_runtime(id, kind="napcat", webui_published_until_ms=None, now_ms=self._clock())
            self._qq_attempts.pop(id, None)
            if session is not None:
                try:
                    await self._adapters["qq"].backfill(session.acct)
                except Exception:
                    log.exception("QQ 上线后补历史失败 account=%s", id)
        except Exception:
            log.exception("QQ 扫码已确认，收尾失败 account=%s", id)
            if self._qq_attempt_current(id, attempt):
                await self._qq_back_to_qr(id, attempt, row)

    async def _qq_back_to_qr(self, id: str, attempt: dict[str, Any], row: dict[str, Any]) -> None:
        """容器重启后若 NapCat 回到扫码，就交出新二维码，不要停在故障。"""
        self.transition(id, "login_required", state_code="WAIT_QRCODE", login_session_id=attempt["session"],
                        state_reason="", prompt={"kind": "WAIT_QRCODE", "text": "请用手机 QQ 扫码并确认登录"})
        attempt["deadline"] = self._clock() + self.cfg.accounts.qr_max_wait_s * 1000
        attempt["refresh_due"] = self._clock()
        await self._qq_refresh(id, attempt, refresh=True)

    @staticmethod
    async def _qq_login_info(ad: Any, account_id: str) -> Optional[dict[str, Any]]:
        """只接受 OneBot 确认的数字 UID；缺身份时不能进入 running。"""
        sess = ad.session_of(account_id)
        if sess is None:
            return None
        try:
            status = await asyncio.wait_for(sess.client.call_action("get_status"), 5)
            if not isinstance(status, dict) or status.get("online") is not True:
                return None
            info = await asyncio.wait_for(sess.client.call_action("get_login_info"), 5)
        except Exception:
            return None
        uid = info.get("user_id") if isinstance(info, dict) else None
        return info if (not isinstance(uid, bool) and isinstance(uid, (int, str))
                        and str(uid).isascii() and str(uid).isdigit() and int(uid) > 0) else None

    # ------------------------------------------------------------------ #97 / #98 QQ WebUI 临时开关(C-35)
    async def set_webui(self, id: str, enable: bool, *, until_ms: Optional[int] = None, actor: str) -> dict[str, Any]:
        """配置和执行结果为准；到期登记不能被误当作管理面已关闭。"""
        row = self.get(id)
        if row["channel"] != "qq":
            raise ApiError(400, "NOT_APPLICABLE", "只有 QQ 支持 NapCat WebUI", reason="channel_not_qq")
        rt = self._store.get_runtime(id) or {}
        now = self._clock()
        registered_until = rt.get("webui_published_until_ms")
        try:
            currently_on = await self._runtime.napcat_webui_is_enabled(row)
            target_until = until_ms if enable else None
            # 已经在听的工作台只改到期登记，不重启。重启会把刚登上的 QQ 打回二维码。
            if enable and currently_on:
                if until_ms is None:
                    if registered_until is None:
                        return {"changed": False, "restart": False, "until_ms": None}
                    target_until = None
                elif registered_until is not None and registered_until > now:
                    return {"changed": False, "restart": False, "until_ms": registered_until}
                else:
                    target_until = until_ms
                self._store.upsert_runtime(id, kind=self._store.RUNTIME_KIND[row["channel"]],
                                           webui_published_until_ms=target_until, now_ms=now)
                self._audit(actor=actor, action="settings.update", account_id=id,
                    detail={"webui": True, "until_ms": target_until, "restart": False}, now_ms=now)
                return {"changed": True, "restart": False, "until_ms": target_until}
            if not enable and not currently_on and registered_until is None:
                return {"changed": False, "restart": False, "until_ms": registered_until}
            # 失败重试时配置可能已写成关闭，但上一进程尚未退出；登记保留即仍要核实重启。
            force_restart = not enable and registered_until is not None
            restarted = await self._runtime.set_napcat_webui(row | {"napcat_restart_required": force_restart}, enable)
        except Exception as exc:
            log.exception("NapCat 管理界面开关失败 account=%s", id)
            raise ApiError(503, "NOT_READY", "NapCat 管理界面配置或重启失败，请重试", reason="napcat_webui_unavailable", retryable=True) from exc
        self._store.upsert_runtime(id, kind=self._store.RUNTIME_KIND[row["channel"]],
                                   webui_published_until_ms=target_until, now_ms=now)
        self._audit(actor=actor, action="settings.update", account_id=id, detail={"webui": enable, "until_ms": until_ms},
            now_ms=now)
        return {"changed": True, "restart": restarted, "until_ms": target_until}

    # ------------------------------------------------------------------ 05 §2.3 QQ 首登序列 ⑤/⑦
    async def _qq_start(self, id: str, row: dict[str, Any], ls: Optional[str] = None) -> None:
        """人发起的启动/登录；免扫失败后继续同一次扫码会话，不靠运行期自恢复触发。"""
        ad = self._adapters.get("qq")
        if ad is None:
            self.transition(id, "error", state_code="ONEBOT_UNREACHABLE", state_reason="QQ 适配器未装配")
            return
        acct = Account(id=id, channel="qq", state=row["state"], self_uid=row.get("self_uid"), self_nick=row.get("self_nick"),
                       state_code=row.get("state_code"), extra={"login_pending": True})
        ls = ls or new_login_session_id()
        self.transition(id, "login_required", state_code="WAIT_QRCODE", login_session_id=ls,
                        prompt={"kind": "WAIT_QRCODE", "text": "请扫码登录 QQ"})
        attempt = self._new_qq_attempt(id, ls)
        if ad.session_of(id) is not None:
            await ad.stop(acct, graceful=True)
        await ad.start(acct)
        deadline = time.monotonic() + self.cfg.accounts.qq_quick_login_wait_s
        while True:
            info = await self._qq_login_info(ad, id)
            if not self._qq_attempt_current(id, attempt):
                return
            if info:
                await self._qq_complete(id, attempt, info)
                return
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(1, max(0, deadline - time.monotonic())))
        # 同一卷可能保留上次 PNG，首张也要求 NapCat 新生成，避免旧文件抢读。
        await self._qq_refresh(id, attempt, refresh=True)

    def qq_login_pending(self, id: str) -> bool:
        attempt = self._qq_attempts.get(id)
        return attempt is not None and self._qq_attempt_current(id, attempt)

    def _qq_attempt_current(self, id: str, attempt: dict[str, Any]) -> bool:
        row = self._store.get_account_full(id)
        return bool(self._qq_attempts.get(id) is attempt and self._current_ls.get(id) == attempt["session"]
                    and row and row.get("enabled") and not row.get("deleted_ms") and row["state"] in LOGIN_PHASE
                    and self._clock() < attempt["deadline"])

    async def _qq_qrcode_failed(self, id: str, attempt: dict[str, Any]) -> None:
        """N consecutive failures in an explicit login flow, with a persistent hourly cap."""
        attempt["qr_failures"] = int(attempt.get("qr_failures", 0)) + 1
        if attempt["qr_failures"] < self.cfg.qq.login_refresh_max_rounds:
            return
        def current() -> bool:
            row = self._store.get_account_full(id)
            return bool(self._qq_attempt_current(id, attempt) and row and row.get("auto_recover")
                        and row.get("desired_state") == "running" and row.get("state") == "login_required"
                        and not self.busy(id))
        if not current():
            return
        budget = self._store.reserve_recovery_attempt("recovery.qq_qr." + id, now_ms=self._clock(),
                                                      maximum=self.cfg.health.container_restart_max)
        if not budget["allowed"]:
            if budget["reason"] in ("recovery_budget_exhausted", "recovery_budget_invalid"):
                self._alerts_firing("QQ_LOGIN_RECOVERY_EXHAUSTED", id, evidence=budget, hint_actions=["open_logs"])
            return
        attempt["qr_failures"] = 0
        trace = ulid(self._clock())
        result = "OK"
        try:
            if not await self._runtime.restart_napcat_qr(self.get(id), current):
                result = "LOGIN_ATTEMPT_CANCELLED"
        except asyncio.CancelledError:
            result = "LOGIN_ATTEMPT_CANCELLED"
            raise
        except Exception as error:
            result = "QQ_LOGIN_RECOVERY_FAILED"
            log.warning("QQ QR recovery failed account=%s trace_id=%s type=%s", id, trace, type(error).__name__)
        finally:
            self._store.insert_audit(kind="system", transport="system", actor="system:qq_login",
                                     action="qq.qrcode.recover", account_id=id, trace_id=trace, result_code=result,
                                     detail={"attempt": budget["attempts"]}, now_ms=self._clock())

    async def _qq_refresh(self, id: str, attempt: dict[str, Any], *, refresh: bool) -> None:
        async with attempt["lock"]:
            if not self._qq_attempt_current(id, attempt) or self.get(id)["state"] != "login_required":
                return
            prompt = {"kind": "WAIT_QRCODE", "text": "请用手机 QQ 扫码并确认登录"}
            reason = ""
            try:
                if self._qq_login_backend is None:
                    raise RuntimeError("not_wired")
                png = await asyncio.wait_for(self._qq_login_backend.qrcode(self.get(id), refresh=refresh), 26)
                if not valid_png(png):
                    raise ValueError("invalid_png")
                attempt["qr_failures"] = 0
                if self._alerts is not None:
                    self._alerts.resolve("QQ_LOGIN_RECOVERY_EXHAUSTED", subject="account:" + id, account_id=id)
                encoded = base64.b64encode(png).decode("ascii")
                previous = (self._prompts.get(id) or {}).get("prompt", {}).get("qrcode_png_b64")
                if refresh and encoded == previous:
                    # 三十秒一刷新时，NapCat 常常还没换图。当前这张仍可扫，不能写成「获取失败」。
                    attempt["refresh_due"] = self._clock() + QR_REFRESH_MS
                    if not (self.get(id).get("state_reason") or ""):
                        return
                    prompt.update(qrcode_png_b64=encoded, expires_at=iso8601(self._clock() + QR_LIFETIME_MS))
                else:
                    prompt.update(qrcode_png_b64=encoded, expires_at=iso8601(self._clock() + QR_LIFETIME_MS))
            except Exception as exc:
                # 上游错误正文可能含二维码，日志只留异常类型。失败不沿用上一张图，界面改成可重试。
                log.info("QQ 二维码未更新 account=%s: %s", id, type(exc).__name__)
                reason = "二维码获取暂不可用，请重试；若持续失败请检查 NapCat 登录初始化"
                prompt["text"] = reason
                await self._qq_qrcode_failed(id, attempt)
            if not self._qq_attempt_current(id, attempt) or self.get(id)["state"] != "login_required":
                return
            attempt["refresh_due"] = self._clock() + QR_REFRESH_MS
            self.transition(id, "login_required", state_code="WAIT_QRCODE", state_reason=reason,
                            login_session_id=attempt["session"], prompt=prompt)

    async def _qq_relogin(self, id: str, ls: str) -> None:
        try:
            row = self.get(id)
            await self._runtime.set_napcat_webui(row, True)
            if self._current_ls.get(id) != ls or self.get(id)["state"] != "logging_in":
                return
            ad = self._adapters.get("qq")
            if ad is not None:
                await ad.stop(Account(id=id, channel="qq", state=row["state"]), graceful=True)
            await self._qq_start(id, self.get(id), ls)
        except Exception:
            if self._current_ls.get(id) == ls:
                self.transition(id, "error", state_code="ONEBOT_UNREACHABLE", state_reason="QQ 登录准备失败，请重试启动")
    def _new_qq_attempt(self, id, ls):
        attempt = {"session": ls, "deadline": self._clock() + self.cfg.accounts.qr_max_wait_s * 1000,
                   "refresh_due": self._clock(), "lock": asyncio.Lock()}
        self._qq_attempts[id] = attempt
        return attempt
