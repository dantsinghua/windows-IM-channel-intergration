"""账号生命周期服务(02 §3.4.1 #2/#4/#5/#6/#7/#9/#10/#11/#19、§2.6 恢复;05 §2.1.1 冷启动全序、§2.5.2 操作集合;00 §8.1 状态机)。

- 状态迁移**只经** ``transition()``:``store.transition``(同事务改 ``accounts.state`` + ``account_runtime.error_since_ms`` 两个动作)+ 发 ``account_state`` 事件
  (payload = Account 序列化 + ``state_before/login_session_id/prompt/error_since_ms``,与 #1/#3 同一份,02 §3.4.1「三处必须同值」)。
- 序列不跳段(00 §8.1):``created → provisioning → starting → login_required → logging_in → running``;免验证时中间态停留 0 秒仍发事件(05-P5)。
- 企点冷启动(05 §2.1.1):④ ``provisioning`` 起容器 → ``starting`` → ⑤ 等 ``boot_completed``(超时 ``error(BOOT_TIMEOUT)``)→ ⑤b ``ensure_root``(失败不阻断、只 warn)
  → ⑥ 安装缺失包 → ⑦⑧ 无凭据准备登录界面 → ``login_required(WAIT_PASSWORD)`` → ⑨ 取凭据(Vault 离线 → ``error(VAULT_UNAVAILABLE)``,
  不回退成让人输入)→ ⑩ ``logging_in`` → ⑪ 由 ``login_fn`` 判定;未接 ⇒ 回 ``login_required`` 等人。
- ``stop``:``stopping``(容器 stop)→ ``stopped`` **之后**、释放额度**之前** ``runtime._purge_ephemeral``(05 §2.5.7 / 02 §2.2.4)。
- ``start`` 前过 ``pool.can_add``(``stopped`` 不占额度但 start 要再过一次);全局启动串行在 ``runtime.start_lock``。
- ``DELETE`` 恒软删(P-09):``deleted_ms``、``desired_state=stopped``、容器停并保留卷;``confirm`` 须等于当前 ``label``;id 不复用(``settings.seq.*`` 只增)。
"""
from __future__ import annotations
import asyncio
import base64
import json
import logging
import time
from typing import Any, Awaitable, Callable, Optional
from .adapters.base import Account
from .api.auth import ApiError
from .api.serialize import account_view
from .account_service import (
    BATCH_ACTIONS, LOGIN_MODES, LOGIN_PHASE, LoginFn, LoginProbeFn, OFFLINE_CODES, PrepareLoginFn,
    SETTINGS_KEYS, STARTABLE, STATE_CACHE_MS, STOPPABLE, _login_not_wired, log,)
from .config import AgentConfig
from .adapters.qq.login import QR_LIFETIME_MS, QR_REFRESH_MS, valid_png
from .runtime.apk import ApkPreparationError
from .vault_client import VaultUnavailable, credential_ref, vault_name
from .alerts import ACCOUNT_OFFLINE, QIDIAN_PROFILE_FALLBACK
from .events import iso8601
from .ids import login_session_id as new_login_session_id, ulid
from .account_service.directory import AccountDirectory
from .account_service.login import AccountLogin
from .account_service.qq import QQAccountSession
from .account_service.lifecycle import AccountLifecycle

class AccountService(AccountDirectory, AccountLifecycle, AccountLogin, QQAccountSession):
    def __init__(self, *, store, events, pool, runtime, vault, cfg: AgentConfig, adapters: dict[str, Any], health,
                 clock: Callable[[], int] = lambda: int(time.time() * 1000), login_fn: Optional[LoginFn] = None,
                 caps_by_op: Optional[dict[str, dict[str, Any]]] = None, pressure=None,
                 prepare_login_fn: Optional[PrepareLoginFn] = None, login_probe_fn: Optional[LoginProbeFn] = None,
                 qq_login_backend=None):
        self._store, self._events = store, events
        self._pool, self._runtime = pool, runtime
        self._vault = vault
        self.cfg = cfg
        self._adapters = adapters
        self._health = health
        self._clock = clock
        self._login_fn: LoginFn = login_fn or _login_not_wired
        self._prepare_login_fn, self._login_probe_fn = prepare_login_fn, login_probe_fn
        self._qq_login_backend = qq_login_backend
        self._qq_attempts: dict[str, dict[str, Any]] = {}
        self._manual_login_probes: set[str] = set()
        self._manual_login_probe_failures: dict[str, tuple[str, str]] = {}
        self._caps_by_op = caps_by_op or {}
        self.pressure = pressure                                # pressure.MemoryWatermark(装配后注入);None = 不判水位
        self._wechat_slot = None                                # wechat_slot.WechatSlot(装配后注入);None = 微信分支退回「本期未接」
        self._wechat_login = None                               # adapters.wechat.WechatLoginFlow(装配后注入)
        self._bus = None                                        # bus.Bus(装配后注入):#17 切换排空 holder 队列用
        self.tasks: dict[str, asyncio.Task] = {}
        self._owned_tasks: set[asyncio.Task] = set()
        self._state_cache: dict[str, tuple[int, str]] = {}
        self.recovering: Optional[tuple[int, int]] = None      # (done, total) 供 P-DASH「正在恢复 2/3」
        self._prompts: dict[str, dict[str, Any]] = {}          # #15:当前等人的提示(内存态;与 account_state.payload.prompt 同一对象)
        self._current_ls: dict[str, str] = {}                  # 进行中的登录尝试 login_session_id(终态即失效)
        self._remind: dict[str, dict[str, Any]] = {}           # login_required 提醒:同 trace_id 每 login_remind_interval_s 重发
        self._pending_self_uid: dict[str, str] = {}            # 执行层读到的 self_uid,等本次登录判 running 时一并落库(05 §2.1.1 ⑪a)
        self._pending_ui_degraded: dict[str, Optional[str]] = {}   # 执行层落 default profile:等 running 后置 degraded(UI_UNEXPECTED)

    # ------------------------------------------------------------------ 基础
    def caps(self, row: dict[str, Any]) -> list[str]:
        ad = self._adapters.get(row["channel"])
        return sorted(ad.capabilities) if ad else []

    def view(self, row: dict[str, Any]) -> dict[str, Any]:
        return account_view(row, self.caps(row))

    def get(self, id: str, *, include_deleted: bool = False) -> dict[str, Any]:
        row = self._store.get_account_full(id)
        if row is None or (row.get("deleted_ms") and not include_deleted):
            raise ApiError(404, "TARGET_NOT_FOUND", f"账号不存在:{id}")
        return row

    def _audit(self, **entry):
        self._store.insert_audit(kind="system", transport="system", result_code="OK", **entry)

    # ------------------------------------------------------------------ 02 §2.6 启动恢复
    async def recover(self) -> list[dict[str, Any]]:
        rows = self._store.list_recover_candidates()
        results: list[dict[str, Any]] = []
        self.recovering = (0, len(rows))
        for i, r in enumerate(rows):
            id = r["id"]
            try:
                ok, reason = await self._recover_one(id, r)
                results.append({"id": id, "ok": ok, "reason": reason})
            finally:
                self.recovering = (i + 1, len(rows))
        self._audit(actor="system:recover", action="account.recover", detail={"results": results}, now_ms=self._clock())
        self.recovering = None
        return results

    async def probe_manual_logins(self) -> None:
        """观察手工完成登录/验证的企点；不取凭据、不重登，旧观察不能覆盖新登录会话。"""
        if self._login_probe_fn is None:
            return
        waiting = ("WAIT_PASSWORD", "WAIT_SMS", "WAIT_CAPTCHA")
        for row in self._store.list_accounts(channel="qidian", state="login_required"):
            aid = row["id"]
            expected_uid = self._login_account(row)
            if (not row.get("enabled") or row.get("state_code") not in waiting or self.busy(aid)
                    or aid in self._manual_login_probes or not isinstance(expected_uid, str)
                    or not expected_uid.isascii() or not expected_uid.isdigit()):
                continue
            session = self._current_ls.get(aid)
            updated_ms = row["updated_ms"]
            self._manual_login_probes.add(aid)
            try:
                report = await asyncio.wait_for(self._login_probe_fn(row), 15)
                fresh = self._store.get_account_full(aid)
                if (not fresh or fresh.get("deleted_ms") or not fresh.get("enabled")
                        or fresh["state"] != "login_required" or fresh.get("state_code") not in waiting
                        or self.busy(aid) or self._current_ls.get(aid) != session
                        or fresh["updated_ms"] != updated_ms or self._login_account(fresh) != expected_uid):
                    continue
                matched = report.get("ready") is True and report.get("self_uid") == expected_uid
                self._note_login_probe_health(aid, report.get("reason"), report.get("stage"), recovered=matched)
                if not matched:
                    continue
                # self_uid 来自实际观察，不用登录名、手机号、邮件地址作缺省 UID。
                profile = report.get("profile") or {}
                if profile.get("selection") == "default" and profile.get("app_version"):
                    self.note_default_profile(aid, profile["app_version"])
                ls = session or new_login_session_id()
                self.transition(aid, "logging_in", login_session_id=ls)
                self._pending_self_uid.pop(aid, None)
                self._login_succeeded(aid, ls, expected_uid)
                if profile.get("selection") == "fallback":
                    self._alerts_firing(QIDIAN_PROFILE_FALLBACK, aid, severity="info",
                                        evidence={"app_version": profile.get("app_version"), "profile": profile.get("version")})
                self._audit(actor="system:accounts", action="account.manual_login_observed", account_id=aid,
                    detail={"source": "readonly_ui", "identity_match": True}, now_ms=self._clock())
            except Exception:
                self._note_login_probe_health(aid, "login_probe_unavailable", "observation")
            finally:
                self._manual_login_probes.discard(aid)

    # ------------------------------------------------------------------ 05 §2.5.4 掉线登记 + 提醒
    def mark_offline(self, id: str, code: str, *, reason: str = "") -> dict[str, Any]:
        """掉线 ⇒ 只做三件事:置 ``login_required(code)``、推 ``account_state``(prompt 引导点「登录」)、``alert(warn)`` 一条;1 小时内第 3 次升 crit;**不自动重登**。"""
        if code not in OFFLINE_CODES:
            raise ValueError(f"掉线原因码须为 {OFFLINE_CODES},得到 {code!r}")
        row = self.get(id)
        if row["state"] not in ("running", "degraded", "logging_in", "login_required"):
            return row
        now = self._clock()
        rt = self._store.get_runtime(id) or {}
        last = rt.get("last_offline_ms")
        cnt = int(rt.get("offline_count_1h") or 0) + 1 if last and now - int(last) < 3600_000 else 1
        self._store.upsert_runtime(id, kind=self._store.RUNTIME_KIND[row["channel"]], last_offline_ms=now, last_offline_code=code, offline_count_1h=cnt, now_ms=now)
        self._current_ls.pop(id, None)
        row = self.transition(id, "login_required", state_code=code, state_reason=reason or f"掉线({code}),请重新登录", login_session_id="",
                              prompt={"kind": code, "text": "请点「登录」重新登录"}, trace_id=ulid(now))
        self._alerts_firing(ACCOUNT_OFFLINE, id, severity="crit" if cnt >= 3 else "warn",
                            evidence={"code": code, "offline_count_1h": cnt, "last_offline_at": iso8601(now)})
        return row

    _alerts = None                                                              # 装配后注入(alerts.Alerts)

    def _alerts_firing(self, code: str, id: str, **kw: Any) -> None:
        if self._alerts is not None:
            self._alerts.firing(code, subject=f"account:{id}", account_id=id, **kw)

    async def login_remind(self) -> int:
        """``login_required`` 期间每 ``[accounts] login_remind_interval_s`` 重发一条同 ``trace_id`` 的提醒事件(控制台去重);不计入告警。"""
        now = self._clock()
        n = 0
        for row in self._store.list_accounts(state="login_required"):
            aid = row["id"]
            rem = self._remind.setdefault(aid, {"trace_id": ulid(now), "last_ms": now})
            if now - rem["last_ms"] < self.cfg.accounts.login_remind_interval_s * 1000:
                continue
            p = self._prompts.get(aid)
            payload = self.view(row) | {"state_before": "login_required", "login_session_id": (p or {}).get("login_session_id", ""),
                                        "prompt": (p or {}).get("prompt"), "remind": True}
            self._events.emit("account_state", payload=payload, account_id=aid, channel=row["channel"], trace_id=rem["trace_id"], now_ms=now)
            rem["last_ms"] = now
            n += 1
        return n

    # ------------------------------------------------------------------ #19 实时状态
    async def state_of(self, id: str) -> dict[str, Any]:
        row = self.get(id)
        now = self._clock()
        hit = self._state_cache.get(id)
        if hit and now - hit[0] <= STATE_CACHE_MS:
            adapter_state = hit[1]
        else:
            ad = self._adapters.get(row["channel"])
            adapter_state = row["state"]
            if ad is not None:
                try:
                    adapter_state = await ad.get_state(Account(id=id, channel=row["channel"], state=row["state"], self_uid=row.get("self_uid"),
                                                               self_nick=row.get("self_nick"), state_code=row.get("state_code")))
                except Exception:
                    adapter_state = "unknown"
            self._state_cache[id] = (now, adapter_state)
        return {"state": row["state"], "state_code": row.get("state_code") or "", "state_reason": row.get("state_reason") or "",
                "adapter_state": adapter_state, "last_seen_at": iso8601(row["last_seen_ms"]) if row.get("last_seen_ms") else None,
                "error_since_ms": row.get("runtime_error_since_ms") if row["state"] == "error" else None}
    def transition(self, id: str, state: str, *, state_code: Optional[str] = None, state_reason: str = "", login_session_id: str = "",
                   prompt: Optional[dict[str, Any]] = None, trace_id: Optional[str] = None, **kw: Any) -> dict[str, Any]:
        now = self._clock()
        # R6-111:state/state_code/state_reason 都未变、无 prompt 且无额外 kw(deleted_ms/desired_state 等)时,不写库不 emit——根治重复 transition 刷屏。
        cur = self._store.get_account_full(id)
        if cur is not None and prompt is None and not kw and not login_session_id and not trace_id \
                and cur["state"] == state \
                and (cur.get("state_code") or "") == (state_code or "") \
                and (cur.get("state_reason") or "") == (state_reason or ""):
            return cur
        before, row = self._store.transition(id, state, state_code=state_code, state_reason=state_reason, now_ms=now, **kw)
        if state in LOGIN_PHASE:
            if login_session_id:
                self._current_ls[id] = login_session_id
            if prompt is not None:
                self._prompts[id] = {"login_session_id": login_session_id or self._current_ls.get(id, ""), "prompt": dict(prompt), "since_ms": now}
            if state == "login_required":                        # 05 §2.5.4:提醒事件与首条同 trace_id
                rem = self._remind.setdefault(id, {"trace_id": trace_id or ulid(now), "last_ms": now})
                rem["last_ms"] = now
                trace_id = trace_id or rem["trace_id"]
        else:                                                    # 登录尝试到达终态即失效(05 §2.0)
            self._prompts.pop(id, None)
            self._current_ls.pop(id, None)
            self._remind.pop(id, None)
        payload = self.view(row) | {"state_before": before, "login_session_id": login_session_id, "prompt": prompt}
        trace_id = trace_id or ulid(now)
        log.info("account_state account=%s from=%s to=%s code=%s trace_id=%s", id, before, state, state_code, trace_id)
        self._events.emit("account_state", payload=payload, account_id=id, channel=row["channel"], trace_id=trace_id, now_ms=now)
        return row

    async def poll_qq_logins(self) -> None:
        """仅观察明确由人开始且仍有效的 QQ 登录尝试；运行期掉线不创建尝试。"""
        for id, attempt in list(self._qq_attempts.items()):
            if self._clock() >= attempt["deadline"] and self._current_ls.get(id) == attempt["session"]:
                self._qq_attempts.pop(id, None)
                await self.stop(id, graceful=True, actor="system:qq_login_timeout")
                await self.wait_idle(id)
                if self.get(id)["state"] == "stopped":
                    self.transition(id, "stopped", state_reason="扫码超时,已停止", desired_state="stopped")
                continue
            if not self._qq_attempt_current(id, attempt):
                if self._qq_attempts.get(id) is attempt:
                    self._qq_attempts.pop(id, None)
                continue
            if self.busy(id) or attempt["lock"].locked():
                continue
            async with attempt["lock"]:
                info = await self._qq_login_info(self._adapters["qq"], id)
                if self._qq_attempt_current(id, attempt) and info:
                    await self._qq_complete(id, attempt, info)
            if self._qq_attempt_current(id, attempt) and self._clock() >= attempt["refresh_due"]:
                await self._qq_refresh(id, attempt, refresh=True)

    async def expire_qq_webui(self) -> None:
        """只处理我方明确登记的临时窗口；失败保留登记，下轮重试，不发起登录。"""
        now = self._clock()
        for row in self._store.list_accounts(channel="qq"):
            runtime = self._store.get_runtime(row["id"]) or {}
            until = runtime.get("webui_published_until_ms")
            if until is None or until > now or self.busy(row["id"]) or self.qq_login_pending(row["id"]):
                continue
            try:
                await self.set_webui(row["id"], False, actor="system:qq_webui_expiry")
            except ApiError:
                log.warning("QQ 临时管理界面到期关闭失败 account=%s", row["id"])

    async def retry_wechat_cancellations(self, *, limit: int = 64) -> dict:
        if self._wechat_slot is None or self._wechat_slot._client is None:
            return {"acknowledged": 0, "pending": True}
        acknowledged = 0
        rows = self._store.con.execute(
            "SELECT key,value_json FROM settings WHERE key LIKE 'wechat.cancel.v1.%' ORDER BY key LIMIT ?",
            (max(0, min(limit, 64)),)).fetchall()
        for row in rows:
            intent = json.loads(row["value_json"])
            try:
                receipt = await self._wechat_slot._client.login_cancel(login_session_id=intent["login_session_id"])
            except Exception:
                continue
            if receipt.get("handoff_acked") is not False:
                self._forget_wechat_cancellation(row["key"])
                acknowledged += 1
        remaining = self._store.con.execute(
            "SELECT 1 FROM settings WHERE key LIKE 'wechat.cancel.v1.%' LIMIT 1").fetchone()
        return {"acknowledged": acknowledged, "pending": remaining is not None}
