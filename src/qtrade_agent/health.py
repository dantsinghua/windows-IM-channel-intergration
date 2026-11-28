"""health 模块(02 §2.2.12;H13/提权宽限窗的 owner = 04)—— Agent 进程内内存态:

- ``mark_rooting(account_id, grace_s)`` / ``is_rooting(account_id)``:06 §2.9.5 ``ensure_root`` 开始时打标记,H06 在 ``now < rooting_until_ms`` 期间不计连接态失败(R6-32;**不落库**)。
- ``h13_firing``:WSL 时钟漂移(04 H13:每 60 s 与 ``GET /wa/v1/time`` 比,|Δ| > 2 s);由 ``timesync.TimeSync`` 维护。
- ``winagent_online`` / ``winagent_version`` / ``user_agent_online``:由 ``app.winagent_probe``(H02,每 ``[winagent] probe_interval_s``)维护;
  ``dockerd_ok`` 由 ``dockerd_probe``(H03)维护。
- ``summary()``:``/system/health`` 免鉴权来源的布尔级摘要(02 #72)。
"""
from __future__ import annotations
from .adapters.base import Account
import time
from typing import Any, Callable, Optional
import logging
import asyncio
from .alerts import H02_WINAGENT_API_DOWN, H03_DOCKERD_DOWN, WINAGENT_AUTH_FAILED, WINAGENT_HEALTH_UNAVAILABLE, WINAGENT_USER_OFFLINE


class Health:
    def __init__(self, *, clock: Callable[[], int] = lambda: int(time.time() * 1000)):
        self._clock = clock
        self._rooting_until: dict[str, int] = {}
        self._h13_firing = False
        self.started_ms = clock()
        self.dockerd_ok: Optional[bool] = None
        self.winagent_online: Optional[bool] = None
        self.winagent_version: Optional[str] = None
        self.user_agent_online: Optional[bool] = None
        self.winagent_fail_streak = 0                 # H02:2 s × 连续 3 次超时才判离线(R-09 去抖)
        self.winagent_checked_ms: Optional[int] = None

    # ---- 提权宽限窗(R6-32)
    def mark_rooting(self, account_id: str, grace_s: int) -> int:
        until = self._clock() + grace_s * 1000
        self._rooting_until[account_id] = until
        return until

    def is_rooting(self, account_id: str) -> bool:
        until = self._rooting_until.get(account_id)
        return until is not None and self._clock() < until

    def rooting_until(self, account_id: str) -> Optional[int]:
        return self._rooting_until.get(account_id)

    # ---- H13 时钟漂移
    def set_h13(self, firing: bool) -> None:
        self._h13_firing = firing

    def h13_firing(self) -> bool:
        return self._h13_firing

    # ---- H02 WinAgent / H03 dockerd
    def set_winagent(self, online: bool, *, version: Optional[str] = None, user_agent: Optional[bool] = None) -> None:
        self.winagent_checked_ms = self._clock()
        if online:
            self.winagent_fail_streak = 0
            self.winagent_online = True
            if version:
                self.winagent_version = version
            if user_agent is not None:
                self.user_agent_online = bool(user_agent)
        else:
            self.winagent_fail_streak += 1
            if self.winagent_fail_streak >= 3 or self.winagent_online is None:
                self.winagent_online = False
                self.user_agent_online = False

    def invalidate_winagent_details(self) -> None:
        # A reachable ping cannot establish authenticated session health.
        self.user_agent_online = None

    def set_dockerd(self, ok: bool) -> None:
        self.dockerd_ok = ok

    # ---- 摘要
    def uptime_s(self) -> int:
        return max(0, (self._clock() - self.started_ms) // 1000)

    def summary(self) -> dict:
        """免鉴权来源只回布尔级摘要(02 #72:WinAgent 不持 Agent 令牌,H01 用)。"""
        return {"ok": True, "agent": True, "dockerd": bool(self.dockerd_ok), "winagent": bool(self.winagent_online),
                "user_agent": bool(self.user_agent_online)}


log = logging.getLogger("qtrade.app")

class AgentHealthChecks:
    # ------------------------------------------------------------------ C-1 实测采样(04 §3.4 / §2.8.4 + 02 #76b 的上游半)
    #: Windows 侧进程名 → 通道。04 §3.4 的 `sample` 行只给 `pid_name`(Windows 侧只能按 PID 反推),
    #: `channel`/`account_id` 由**回写方**补(裁决 A-17);认不出的留 NULL = 宿主机进程(02 §3.2 允许)。
    PID_NAME_CHANNEL = {"wechat.exe": "wechat", "weixin.exe": "wechat"}
    async def _qq_login_required(self, account_id: str, state_code: str) -> None:
        """Record an observed H08 outage without starting a login attempt."""
        row = self.store.get_account_full(account_id)
        if (not row or not row.get("enabled") or row.get("desired_state") != "running"
                or self.accounts.busy(account_id) or self.accounts.qq_login_pending(account_id)
                or (row.get("state") == "login_required" and row.get("state_code") == state_code)):
            return
        self.accounts.mark_offline(account_id, state_code, reason="NapCat connection unavailable (H08)")

    async def _qq_recovered(self, account_id: str, _state_code: str) -> None:
        """Only reverse an H08-owned downgrade; manual stop and login always win."""
        row = self.store.get_account_full(account_id)
        if (row and not row.get("deleted_ms") and row.get("enabled") and row.get("self_uid")
                and row.get("desired_state") == "running" and row.get("state") == "login_required"
                and row.get("state_code") == "TOKEN_EXPIRED" and not self.accounts.busy(account_id)
                and not self.accounts.qq_login_pending(account_id)
                and (self.qqhealth.state_of(account_id).login_required_sent or "H08" in (row.get("state_reason") or ""))):
            self.accounts.transition(account_id, "running", state_code=None, state_reason="NapCat heartbeat recovered (H08)")
            self.alerts.resolve("ACCOUNT_OFFLINE", subject="account:" + account_id, account_id=account_id)

    async def monitor_tick(self) -> None:
        """04 §2.4.5:每 ``[monitor] sample_interval_s`` 采一轮 ``raw``,顺带做 1m/1h 降采样。

        🔴 这是 ``pool_calibrate`` 与 #77 的**唯一数据源** —— 没有它自校准在空库上恒回「无建议」。
        """
        await self.sampler.sample_once()
        await asyncio.to_thread(self.sampler.roll_up)

    async def disk_tick(self) -> None:
        """§2.8.8 三级水位:每 15 s 量一次 ``data_dir`` 余量,翻档时发 ``H12_DISK_LOW`` 并切运行期开关。"""
        await asyncio.to_thread(self.maintenance.check_watermark)

    async def calib_tick(self) -> None:
        """04 §2.5.3:漂移检查(>30% 持续 1h ⇒ ``POOL_CALIBRATION_DRIFT``)+ 零账号持续 ≥5 min 自动重测。"""
        running = sum(1 for r in self.store.list_accounts(state="running") if r["host"] == "wsl")
        self.calibrator.note_running_count(running)
        self.calibrator.maybe_auto_calibrate()
        self.calibrator.check_drift()

    async def sample_observed(self, *, duration_s: float = 5.0) -> dict[str, Any]:
        """实测采样一轮并回写候选。

        04 §3.4 逐字:WinAgent 的 ``POST /probe {mode:'sample'}`` **只返回不落库**;三侧(容器 / WSL /
        Windows)的候选由 **Agent 聚合后经 ``PUT /probes {kind:'observed', rows}`` 写一次** ——
        各写各的会让同一条连接的 ``hits`` 被算两遍(唯一索引按 ``(account_id, ip, port, proto)`` 累加)。
        回写方补 ``side``(自己从哪侧采的)与能反推的 ``channel``/``account_id``。
        """
        out = await self.winagent.sample_probe(duration_s=duration_s)
        wechat_running = [a["id"] for a in self.store.list_accounts(channel="wechat", state="running")]
        rows: list[dict[str, Any]] = []
        for raw in (out.get("rows") or []):
            row = dict(raw)
            row["side"] = row.get("side") or "windows"              # Windows 侧采的,WinAgent 不给这一列
            if not row.get("channel") and (channel := self.PID_NAME_CHANNEL.get(str(row.get("pid_name") or "").lower())):
                row["channel"] = channel
            # 微信在 Windows 侧只有一个槽位(05 §2.4):恰好一个 running 才归它,否则留 NULL 不猜
            if row.get("channel") == "wechat" and not row.get("account_id") and len(wechat_running) == 1:
                row["account_id"] = wechat_running[0]
            rows.append(row)
        written = await self.winagent.write_observed(rows) if rows else 0
        log.info("实测采样回写 %d/%d 行(sampled_at=%s)", written, len(rows), out.get("sampled_at"))
        return {"sampled_at": out.get("sampled_at"), "duration_s": out.get("duration_s"), "rows": rows, "written": written}

    def _settle_winagent_detail(self, code: str) -> None:
        if code not in self._winagent_detail_settled:
            # Reconcile a real persisted firing, not a fabricated recovery.
            row = self.store.con.execute(
                "SELECT json_extract(payload_json, ?) FROM events_outbox "
                "WHERE target=? AND event=? AND json_extract(payload_json, ?)=? "
                "AND json_extract(payload_json, ?)=? ORDER BY seq DESC LIMIT 1",
                ("$.state", "ws", "alert", "$.code", code, "$.subject", "host"),
            ).fetchone()
            recover = self.alerts.settle if row and row[0] == "firing" else self.alerts.resolve
            recover(code, subject="host")
            self._winagent_detail_settled.add(code)
        else:
            self.alerts.resolve(code, subject="host")

    async def winagent_probe(self) -> None:
        """H02:``GET /wa/v1/ping``(无鉴权 2 s)→ 在线再 ``GET /wa/v1/health`` 取 user_agent / host 快照 → pool 的 windows 池输入(02 §2.5 降级 ①)。"""
        pong = await self.winagent.ping()
        if pong is None:
            # 04 §2.6.3 末:「Agent 缓存主机 IP,**H02 失败时重新发现**(子网可能变了)」——
            # 并按同节的择优:host.json 与默认网关不一致时以能 ping 通 /wa/v1/ping 的那个为准(discover 里记 warn)。
            self.winagent.forget_base_url()
            pong = await self.winagent.discover() and await self.winagent.ping()
        if pong is None:
            self.health.set_winagent(False)
            if self.health.winagent_online is False:
                # 02 §3.7 登记 `H02_WINAGENT_API_DOWN`(crit,subject=host,事件族 alert):去抖满 3 次判离线后才发。
                # `checks.H02` 与 `alerts` 必须同源,否则 #72 同一次响应里会出现 checks.H02=firing 而 alerts=[]。
                self.alerts.firing(H02_WINAGENT_API_DOWN, subject="host")
                self.pool.set_windows(known=False)
                self.pressure.evaluate(None)                                   # 读不到整机内存 = unknown,不阻断
            return
        if not self._winagent_alert_settled:
            # 重启会清空内存告警，但旧 firing 仍在 outbox；首次真实成功补齐恢复。
            self.alerts.settle(H02_WINAGENT_API_DOWN, subject="host")
            self._winagent_alert_settled = True
        else:
            self.alerts.resolve(H02_WINAGENT_API_DOWN, subject="host")
        h = await self.winagent.health()
        if h is None:
            self.health.set_winagent(True, version=self.winagent.last_version)
            self.health.invalidate_winagent_details()
            self.pool.set_windows(known=False)
            self.pressure.evaluate(None)
            reason = self.winagent.last_health_error or "unavailable"
            code = WINAGENT_AUTH_FAILED if reason in {"no_token", "unauthorized", "forbidden"} else WINAGENT_HEALTH_UNAVAILABLE
            self.alerts.firing(code, subject="host", hint_actions=["open_env"],
                               evidence={"reason": reason, "http_status": self.winagent.last_health_status,
                                         "endpoint": "/wa/v1/health"})
            return
        for code in (WINAGENT_AUTH_FAILED, WINAGENT_HEALTH_UNAVAILABLE):
            self._settle_winagent_detail(code)
        self.health.set_winagent(True, version=h.get("version") or self.winagent.last_version, user_agent=h["user_agent"])
        if h["user_agent"]:
            self._settle_winagent_detail(WINAGENT_USER_OFFLINE)
        else:
            self.alerts.firing(WINAGENT_USER_OFFLINE, subject="host", hint_actions=["open_env"],
                               evidence={"reason": "user_agent_offline"})
        host = h.get("host") or {}
        modules = h.get("modules") or {}
        self.pool.set_windows(total_mb=host.get("total_mb"), available_mb=host.get("available_mb"),
                              wechat_enabled=(modules.get("wechat") == "enabled"), known=True)
        # R6-98:`host.wsl_vm_mb` 是 WinAgent.monitor 量到的 vmmem 进程 RSS(实占、随时波动),**不是** `.wslconfig memory=`;
        # 真机曾被它把 wsl.total_mb 从 28050 写成 5691,叠加校准出的 reserved 5375 ⇒ 剩余 316,企点永远 409。
        # wsl 池 total 由 Pool 启动时读 VM 内 MemTotal 刷新(02 §2.2.5),这里不再覆盖。
        # E-19 内存水位:整机可用内存 → warn/critical;critical 时只对显式开了 auto_stop_on_pressure 的账号按 LRU 逐停
        self.pressure.evaluate(host.get("available_mb"))
        await self.pressure.enforce()

    async def dockerd_probe(self) -> None:
        ok = await self.runtime.dockerd_ok()
        self.health.set_dockerd(ok)
        # 02 §3.7 登记 `H03_DOCKERD_DOWN`(crit,subject=wsl,事件族 alert);同 H02,与 `checks.H03` 同源。
        if ok:
            if not self._dockerd_alert_settled:
                self.alerts.settle(H03_DOCKERD_DOWN, subject="wsl")
                self._dockerd_alert_settled = True
            else:
                self.alerts.resolve(H03_DOCKERD_DOWN, subject="wsl")
            self._schedule_recovery()
        else:
            self.alerts.firing(H03_DOCKERD_DOWN, subject="wsl")

    async def h13_probe(self) -> None:
        if self.health.winagent_online:
            await self.timesync.probe()

    # ------------------------------------------------------------------ 周期任务
    def running_qidian_accounts(self) -> list[Account]:
        out = []
        for row in self.store.list_accounts(channel="qidian"):
            if (row["state"] not in ("running", "degraded") or not row.get("enabled")
                    or (row["state"] == "degraded" and not row.get("self_uid"))):
                continue
            seq = int(row["seq"])
            out.append(Account(id=row["id"], channel="qidian", state=row["state"], self_uid=row.get("self_uid"), self_nick=row.get("self_nick"),
                               state_code=row.get("state_code"), app_version=row.get("runtime_app_version"),
                               extra={"adb_serial": row.get("adb_serial") or f"127.0.0.1:{16000 + seq}"}))
        return out

    async def qidian_poll_all(self) -> None:
        for acct in self.running_qidian_accounts():
            await self.adapters["qidian"].poll(acct)

    async def qidian_gaps_all(self) -> None:
        for acct in self.running_qidian_accounts():
            await self.adapters["qidian"].check_group_gaps(acct)

    async def wechat_poll_all(self) -> None:
        """05 §2.4.4 ⑦:**每账号周期是动态的** —— 平时 ``[adapters.wechat] poll_interval_s``(5 s),
        发送确认期 ``confirm_poll_interval_ms``(1 s)。scheduler 只有固定间隔,故这里每秒一轮、自己判到点。"""
        ad = self.adapters.get("wechat")
        if ad is None:
            return
        now = self.clock()
        # R6-111:degraded 也保留读轮询(只读),让回填能续读、读恢复自动回 running;旧实现只轮询 running 致降级后回填永久中断。
        for row in self.store.list_accounts(channel="wechat"):
            if (row["state"] not in ("running", "degraded") or not row.get("enabled")
                    or row.get("desired_state") != "running" or self.accounts.busy(row["id"])
                    or row.get("state_code") == "KEY_FAIL" or now < self._wechat_next_due.get(row["id"], 0)):
                continue
            acct = self._wechat_account(row)
            try:
                await ad.poll(acct)
            finally:
                self._wechat_next_due[row["id"]] = self.clock() + int(self.wechat_poller.interval_s(row["id"]) * 1000)

    @staticmethod
    def _wechat_account(row: dict) -> Account:
        return Account(id=row["id"], channel="wechat", state=row["state"], self_uid=row.get("self_uid"),
                       self_nick=row.get("self_nick"), state_code=row.get("state_code"))
