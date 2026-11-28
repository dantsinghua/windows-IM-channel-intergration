from __future__ import annotations
import asyncio
from typing import Any, Optional
from ..adapters.base import Account
from ..api.auth import ApiError
from . import STOPPABLE, _invalid, log, STARTABLE
from ..ids import login_session_id as new_login_session_id
from ..runtime.apk import ApkPreparationError

class AccountLifecycle:
    def _spawn(self, id: str, coro) -> asyncio.Task:
        t = asyncio.create_task(coro, name=f"account:{id}")
        self.tasks[id] = t
        self._owned_tasks.add(t)
        t.add_done_callback(self._owned_tasks.discard)
        return t

    async def wait_quiescent(self) -> None:
        """Keep accepted account actions owned until their actual tasks exit."""
        while self._owned_tasks:
            await asyncio.gather(*(asyncio.shield(t) for t in tuple(self._owned_tasks)),
                                 return_exceptions=True)

    async def wait_idle(self, id: str) -> None:
        """等该账号在途的后台序列结束(测试 / recover 用);被取消的序列(login_cancel)不把 CancelledError 冒给等待者(R6-57 ⑩)。"""
        t = self.tasks.get(id)
        if t is not None:
            try:
                await t
            except asyncio.CancelledError:
                if not t.cancelled():
                    raise                                       # 等待者自己被取消
            except Exception:
                pass

    def busy(self, id: str) -> bool:
        t = self.tasks.get(id)
        return t is not None and not t.done()

    async def restart(self, id: str, *, actor: str) -> dict[str, Any]:
        row = self.get(id)
        self._require_available(id, row, "账号已停用")
        if row["channel"] == "wechat" and row["state"] == "degraded" and row.get("state_code") == "WECHAT_READ_FAILED":
            return self._begin_read_retry(row, actor=actor)
        if row["state"] in ("stopped", "created", "error"):
            self._require_capacity(row["channel"], exclude_account_id=id)

        async def seq() -> None:
            if row["state"] in STOPPABLE:
                self.transition(id, "stopping", desired_state="stopped")
                await self._stop_sequence(id, graceful=True)
            self.transition(id, "provisioning", desired_state="running")
            await self._start_sequence(id)

        self._spawn(id, seq())
        return {"state": "stopping" if row["state"] in STOPPABLE else "starting"}

    # ------------------------------------------------------------------ #10 stop
    async def stop(self, id: str, *, graceful: bool = True, actor: str) -> dict[str, Any]:
        row = self.get(id)
        if row["state"] in ("stopped", "disabled", "created"):
            self._store.set_desired_state(id, "stopped", now_ms=self._clock())
            return {"state": row["state"], "already": True}
        if self.busy(id):
            await self._cancel_task(self.tasks[id])
        self.transition(id, "stopping", desired_state="stopped")
        self._spawn(id, self._stop_sequence(id, graceful=graceful))
        return {"state": "stopping"}

    async def _stop_sequence(self, id: str, *, graceful: bool) -> None:
        row = self._store.get_account_full(id)
        try:
            if row["channel"] == "qq":
                self._qq_attempts.pop(id, None)
                ad = self._adapters.get("qq")
                if ad is not None:
                    await ad.stop(Account(id=id, channel="qq", state=row["state"]), graceful=graceful)
            if row["channel"] != "wechat":
                await self._runtime.stop(row, graceful=graceful)
            row = self.transition(id, "stopped", desired_state="stopped")          # 账号已置 stopped 之后……
            if row["channel"] != "wechat":
                await self._runtime._purge_ephemeral(row)                            # ……同步清可再生临时数据(05 §2.5.7)……
            else:
                self._release_holder(id)                                             # 微信释放槽位(收口到 WechatSlot)
            self._pool.release(id)                                                  # ……再释放额度
        except Exception as e:
            log.exception("stop 序列失败 account=%s: %s", id, e)
            self.transition(id, "error", state_code="CONTAINER_EXIT", state_reason=f"停止失败:{e}")

    # ------------------------------------------------------------------ #5 enable / #6 disable
    async def enable(self, id: str, *, actor: str) -> dict[str, Any]:
        row = self.get(id)
        if row["enabled"] and row["state"] != "disabled":
            return row
        return self.transition(id, "stopped", enabled=True, desired_state="stopped")        # disabled → stopped;不自动 start

    async def disable(self, id: str, *, graceful: bool = True, actor: str) -> dict[str, Any]:
        row = self.get(id)
        if row["state"] == "disabled":
            return row
        if row["state"] in STOPPABLE or self.busy(id):
            await self.stop(id, graceful=graceful, actor=actor)                 # 先 stop(有副作用,故不是 PATCH)
            await self.wait_idle(id)
        return self.transition(id, "disabled", enabled=False, desired_state="stopped")

    # ------------------------------------------------------------------ #7 软删
    async def delete(self, id: str, *, confirm: Optional[str], actor: str) -> dict[str, Any]:
        row = self.get(id)
        if confirm != row["label"]:
            raise _invalid("confirm 须等于当前 label(二次确认)", "confirm_mismatch", "/confirm")
        if row["state"] in STOPPABLE or self.busy(id):
            await self.stop(id, graceful=True, actor=actor)
            await self.wait_idle(id)
        self.transition(id, "stopped", deleted_ms=self._clock(), desired_state="stopped")
        if row["channel"] == "wechat":
            self._release_holder(id)
        return {"deleted": True, "data_kept": True, "id": id}

    def _release_holder(self, id: str) -> int:
        """微信 holder 释放的唯一落点:装配后走 ``WechatSlot.release_holder``(槽位语义收在一个模块),否则退回 store。"""
        if self._wechat_slot is not None:
            return int(self._wechat_slot.release_holder(id, now_ms=self._clock()))
        return int(self._store.wechat_slot_release_holder(id, now_ms=self._clock()))
    @staticmethod
    async def _cancel_task(task):
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def _cancel_account_task(self, id):
        task = self.tasks.get(id)
        if task is not None and not task.done():
            await self._cancel_task(task)

    def _require_available(self, id, row, disabled_message):
        if not row["enabled"]:
            raise ApiError(409, "NOT_APPLICABLE", disabled_message, reason="account_disabled")
        if self.busy(id):
            raise ApiError(409, "NOT_APPLICABLE", "账号正在切换状态", reason="busy")

    # ------------------------------------------------------------------ #9 start / #11 restart
    async def start(self, id: str, *, actor: str) -> dict[str, Any]:
        row = self.get(id)
        self._require_available(id, row, "账号已停用,先 enable")
        if row["channel"] == "wechat" and row["state"] == "degraded" and row.get("state_code") == "WECHAT_READ_FAILED":
            return self._begin_read_retry(row, actor=actor)
        # R6-91:微信首登卡在取钥 / UI 树(degraded + KEY_FAIL|WAIT_UI_TREE)⇒ 允许 start 重跑登录流(**不登出微信**,
        # WinAgent 按「已登录」路径走:仪式可见即跳 → identified → 回填/绑定 → 取钥)。否则这类号只能删了重建。
        # 微信已开着、登录会话却丢了(会话代理重启 / 停在讲述人):允许重跑取钥,不要求先停号
        # 锁屏不是丢登录态，解锁自己回 running，start 保持 already。
        wechat_resume = (row["channel"] == "wechat" and row["state"] in ("login_required", "logging_in", "degraded")
                         and (row.get("state_code") or "") != "SCREEN_LOCKED")
        if row["state"] not in STARTABLE and not wechat_resume:
            if row["state"] in ("login_required", "logging_in", "running", "degraded", "starting", "provisioning"):
                return {"state": row["state"], "already": True}
            raise ApiError(409, "NOT_APPLICABLE", f"当前状态 {row['state']} 不可 start", reason="bad_state")
        self._require_capacity(row["channel"], exclude_account_id=id)      # R6-55:排除自身(created 已计入 used)
        if row["channel"] == "wechat":
            if not self._health.winagent_online:
                raise ApiError(503, "NOT_READY", "WinAgent 离线", reason="winagent_offline", retryable=True)
            if not self._health.user_agent_online:
                raise ApiError(503, "NOT_READY", "WinAgent 会话代理不在线", reason="winagent_user_offline", retryable=True)
        self.transition(id, "provisioning", desired_state="running")
        self._spawn(id, self._start_sequence(id))
        return {"state": "starting"}

    async def _start_sequence(self, id: str) -> None:
        row = self._store.get_account_full(id)
        try:
            if row["channel"] == "wechat":
                await self._wechat_start(id)
                return
            await self._runtime.start(row)                                       # ④ docker run/start(全局串行)
            row = self.transition(id, "starting", state_reason=(
                "正在启动 Android，随后检查 DNS/TCP 并完成企点协议与登录界面初始化"
                if row["channel"] == "qidian" else ""))
            if row["channel"] == "qidian":
                if not await self._runtime.wait_boot(row):                        # ⑤ 等 boot_completed
                    self.transition(id, "error", state_code="BOOT_TIMEOUT", state_reason=f"boot_completed 超时 {self.cfg.runtime.boot_timeout_s}s")
                    return
                await self._runtime.ensure_root(row)                             # ⑤b 提权;失败只 warn,不阻断
                report = await self._runtime.check_qidian_network(row)
                if not report["ok"]:
                    prefix = "Android 网络探测未完成" if report["result"] == "SKIPPED" else "Android 网络预检失败"
                    details = "; ".join(f"{item.get('host') or 'target'}:{item.get('port') or '-'} "
                                        f"{item['stage']}/{item['result']}({item['detail']})"
                                        for item in report["targets"][:3])
                    self.transition(id, "error", state_code="NETWORK_UNAVAILABLE",
                                    state_reason=f"{prefix}: {report['result']} {details}；检查后重试启动")
                    return
                await self._runtime.prepare_qidian(row)                          # ⑥ 缺包安装并复查
                if self._prepare_login_fn is not None:
                    try:
                        if await self._prepare_login_fn(row) is False:          # ⑦⑧ 无凭据准备，完成后才发布 WAIT_PASSWORD
                            raise RuntimeError("企点登录界面尚未就绪")
                    except Exception:
                        log.warning("企点登录界面准备失败 account=%s", id)
                        self.transition(id, "error", state_code="UI_UNEXPECTED", state_reason="企点登录界面准备失败")
                        return
                await self._login_phase(id, row)
            else:
                await self._qq_start(id, row)
        except ApkPreparationError as e:
            self.transition(id, "error", state_code=e.code, state_reason=str(e))
        except Exception as e:
            log.exception("start 序列失败 account=%s: %s", id, e)
            self.transition(id, "error", state_code="CONTAINER_EXIT", state_reason=f"启动失败:{e}")

    # ------------------------------------------------------------------ 05 §2.4 微信登录流
    async def _wechat_start(self, id: str) -> None:
        """05 §2.4.2:行级 claim 槽位(02 §2.2.5)→ ``WechatLoginFlow`` 驱动相位与状态。

        ``WechatLoginFlow.run`` 自己做 ``provisioning → starting``(``_enter_starting`` 幂等),故此处不再 transition。"""
        if self._wechat_slot is None or self._wechat_login is None:
            self.transition(id, "starting")
            self.transition(id, "login_required", state_code="WAIT_QRCODE", state_reason="微信登录流未装配")
            return
        ls = new_login_session_id()
        if not self._wechat_slot.claim(id, ls):
            slot = self._wechat_slot.view()
            if slot.pending != id and slot.holder != id:
                self.transition(id, "stopped", state_reason="微信槽位被占用", desired_state="stopped")
                return
        await self._wechat_login.run(id, ls)

    def _begin_read_retry(self, row: dict[str, Any], *, actor: str) -> dict[str, Any]:
        """Keep the slot and keys; retry only the failed read operation."""
        id = row["id"]
        async def run() -> None:
            ad = self._adapters["wechat"]
            acct = Account(id=id, channel="wechat", state=row["state"], state_code=row.get("state_code"),
                           self_uid=row.get("self_uid"), self_nick=row.get("self_nick"))
            await ad.retry_read(acct)
            state, code, reason = await ad.probe_state(acct)
            current = self._store.get_account_full(id)
            if (current and current.get("enabled") and not current.get("deleted_ms")
                    and current["state"] in ("running", "degraded")
                    and current.get("desired_state") == row.get("desired_state")):
                self.transition(id, state, state_code=code, state_reason=reason)
        self._spawn(id, run())
        self._store.insert_audit(kind="system", transport="system", actor=actor, action="wechat.read.retry",
                                 account_id=id, result_code="ACCEPTED", now_ms=self._clock())
        return {"state": row["state"], "read_retry": True}

    async def _recover_one(self, id: str, r: dict[str, Any]) -> tuple[bool, Optional[str]]:
        try:
            if self.pressure is not None and self.pressure.blocked():        # E-19:critical 水位下尚未拉起的一律跳过,已在跑的不动
                return False, "mem_pressure"
            if r["channel"] == "wechat":
                win = self._store.pool_get("windows") or {}
                holder = win.get("slot_holder") or ""
                if holder and holder != id:
                    self.transition(id, "stopped", state_reason=f"微信槽位被 {holder} 占用", desired_state="stopped")
                    return False, "slot_held"
                # 微信没有容器。槽位已经是自己时，桌面客户端还在，不能按「容器没了」打成 stopped 再 start
                # （start 会因槽位被自己占用而 409，账号就停在 stopped）。
                if holder == id:
                    if r["state"] != "running":
                        self.transition(id, "running", state_reason="")
                    return True, "wechat_attached"
            if r["channel"] != "wechat" and r["state"] in ("running", "degraded", "login_required", "logging_in"):
                info = await self._runtime.inspect(r, fresh=True)
                if info.running:
                    if r["channel"] == "qq" and r["state"] in ("login_required", "logging_in"):
                        self._spawn(id, self._qq_start(id, self.get(id)))
                        return True, "qq_login_resume"
                    if r["channel"] == "qq" and r["state"] == "running":
                        ad = self._adapters.get("qq")
                        if ad is not None and ad.session_of(id) is None:
                            await ad.start(Account(id=id, channel="qq", state="running",
                                                   self_uid=r.get("self_uid"), self_nick=r.get("self_nick")))
                    return True, "already_running"
                self.transition(id, "stopped")           # 容器不在跑:按 stopped 重走 start
            elif r["state"] not in STARTABLE:
                self.transition(id, "stopped")
            current = self._store.get_account_full(id)
            if not current or current.get("deleted_ms") or not current.get("enabled") or current.get("desired_state") != "running":
                return False, "recovery_cancelled"
            res = await self.start(id, actor="system:recover")
            await self.wait_idle(id)
            return True, res.get("state")
        except ApiError as e:
            log.warning("恢复 %s 跳过:%s %s", id, e.code, e.message)
            return False, e.reason or e.code
        except Exception as e:                            # 任一步失败不阻塞下一账号
            log.exception("恢复 %s 失败: %s", id, e)
            self.transition(id, "error", state_code="CONTAINER_EXIT", state_reason=f"恢复失败:{e}")
            return False, str(e)

    async def _drain_account(self, account_id: str, timeout_s: float) -> bool:
        """#17 切换第 ① 步:等该账号的总线队列跑完(上限 ``[adapters.wechat] switch_drain_timeout_s``)。

        返回 True = 排空;False = 超时(队列里未跑完的由总线自己按 TIMEOUT 收尾)。总线未装配 ⇒ 视作已排空。"""
        if self._bus is None:
            return True
        q = self._bus._queues.get(account_id)
        if q is None:
            return True
        try:
            await asyncio.wait_for(q.join(), timeout=timeout_s)
            return True
        except asyncio.TimeoutError:
            return False

    # ------------------------------------------------------------------ #17 / #18 微信切换
    async def switch(self, id: str, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        """#17 ``POST /accounts/{id}/switch``:出参字面键集顶层平铺(R6-55)``{holder_before, target, login_session_id}``。"""
        if self._wechat_slot is None:
            raise ApiError(503, "NOT_READY", "微信槽位模块未装配", reason="wechat_not_wired", retryable=True)
        return await self._wechat_slot.switch(
            id, confirm=bool(body.get("confirm", False)), actor=actor,
            stop_account=self._switch_stop_account,
            begin_login=self._switch_begin_login,
            drain=self._drain_account)

    async def switch_new(self, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
        """#18 ``POST /accounts/switch``(``body.target='new'``):先建 ``wxNN`` 行(``created``/``wxid=NULL``)再走同一条 switch。"""
        row = await self.create({"channel": "wechat", "label": body.get("label") or "新微信",
                                 "login": {"mode": "qrcode", "remember": False}}, actor=actor, pool_check=False)
        return await self.switch(row["id"], body, actor=actor)

    async def _switch_stop_account(self, holder: str) -> None:
        await self.stop(holder, graceful=True, actor="system:wechat_switch")
        await self.wait_idle(holder)

    async def _switch_begin_login(self, target: str, ls: str) -> None:
        if self._wechat_login is None:
            raise RuntimeError("微信登录流未装配")
        self._spawn(target, self._wechat_login.run(target, ls))
