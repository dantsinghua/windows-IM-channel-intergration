from __future__ import annotations
import asyncio
from typing import Optional


class CommandExecution:
    def _finish_interrupted_wechat(self, job, message: str) -> bool:
        if not (job.acct.channel == "wechat" and job.msg_id):
            return False
        self.store.mark_out_state(job.msg_id, "UNCONFIRMED")
        self._finalize(job, bus._wechat_unknown(job.cmd.trace_id or "", message))
        return True

    def _fail_job(self, job, code: str, trace: str, message: str, **detail) -> None:
        self._finalize(job, bus._err_result(code, trace, bus.CommandError(message, **detail)))

    async def close(self) -> None:
        tasks = [*self._consumers.values(), *self._confirm_tasks]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (bus.asyncio.CancelledError, Exception):
                pass
        self._consumers.clear()
        self._confirm_tasks.clear()
        for q in self._queues.values():
            while not q.empty():
                item = q.get_nowait()
                if isinstance(item, bus._Job) and not item.done.done():
                    self._fail_job(item, "INTERNAL", item.cmd.trace_id or "", "Agent stopped before completion", needs_human=True)
                q.task_done()
        self._queues.clear()
        for job in list(self._jobs.values()):
            if not job.done.done():
                if not self._finish_interrupted_wechat(job, 'Agent stopped after send began; review the original conversation without resending'):
                    self._finalize(job, bus.CommandResult(ok=False, code="INTERNAL", trace_id=job.cmd.trace_id or "", error=bus.CommandError("Agent stopped; execution outcome requires review", reason="shutdown_outcome_unknown", needs_human=True)))
        self._jobs.clear()

    async def _consume(self, account_id: str, q: asyncio.Queue) -> None:
        while True:
            item = await q.get()
            self._executing.add(account_id)
            try:
                if isinstance(item, bus._Job):
                    await self._execute(item)
                else:                                   # 内部指令:确认窗内的加速轮 poll(only_sessions)
                    acct, only = item
                    await self.adapters[acct.channel].poll(acct, only_sessions=only)
            except bus.DiskFullError as e:
                # 🔴 02 §2.8.8「写入报错**先判磁盘满**(诊断顺序固定)」:`store`/`mail`/`media` 的写失败
                # 统一回结果码 `DISK_FULL`(HTTP 507,00 §8.3/§10 R-02)、`retryable=false`、`needs_human=true`
                # ——**非磁盘类写失败才回落 `INTERNAL`**。这条必须排在下面的 `except Exception` **之前**,
                # 否则盘满会被兜成 `INTERNAL` + `retryable=true`,调用方自动重试正是 §2.8.8 明文禁止的那件事。
                bus.log.error("bus 写路径磁盘满 account=%s: %s", account_id, e.message)
                if isinstance(item, bus._Job) and not item.done.done():
                    self._fail_job(item, "DISK_FULL", item.cmd.trace_id or "", e.message, reason="disk_full", retryable=False, needs_human=True)
            except Exception as e:                      # 单条指令的异常不杀消费者
                bus.log.exception("bus consumer error account=%s: %s", account_id, e)
                if isinstance(item, bus._Job) and not item.done.done():
                    if not self._finish_interrupted_wechat(item, 'Send outcome is unknown after execution was interrupted; review the original conversation'):
                        self._fail_job(item, "INTERNAL", item.cmd.trace_id or "", "Command execution failed; consult its trace", needs_human=bool(item.msg_id))
            finally:
                self._executing.discard(account_id)
                q.task_done()

    # ------------------------------------------------------------------ 执行(在账号队列里)
    async def _execute(self, job: _Job) -> None:
        if job.done.done():
            return
        current = self._load_account(job.cmd.account_id)
        if current is None:
            self._fail_job(job, "TARGET_NOT_FOUND", job.cmd.trace_id or "", "Account no longer exists")
            return
        if job.cmd.op.startswith("send_") and current.self_uid != job.acct.self_uid:
            self._fail_job(job, "GATE_BLOCKED", job.cmd.trace_id or "", "Native account changed; old command was not sent", reason="native_account_changed")
            return
        job.acct = current
        cmd, acct, adapter = job.cmd, job.acct, self.adapters[job.acct.channel]
        if self.gate is not None and cmd.op.startswith("send_"):
            row = self.store.get_account(acct.id)
            blocked = self.gate.check(row, cmd.op, cmd.args) if row else bus.CommandError("Account unavailable")
            if blocked is not None:
                self._finalize(job, bus._err_result("GATE_BLOCKED", cmd.trace_id or "", blocked))
                return
        started = self.clock()
        if bus.qidian_claim.trusted(cmd):
            cmd._qidian_started = (started, bus.time.monotonic())
        self.store.command_started(cmd.trace_id, started)
        if cmd.op.startswith("send_"):
            # 写路径前置闸(`.omc/handoffs/wechat-channel.md` ⑥(c) / 既有缺陷 3):**先问适配器能不能写,再落 SENDING 行**。
            # 原顺序「先落 SENDING → 再问适配器」会在微信 KEY_FAIL / SCREEN_LOCKED 下留一条注定 FAILED 的出向行。
            guard = getattr(adapter, "write_guard", None)
            if guard is not None:
                blocked = guard(acct)
                if blocked is not None:
                    blocked.trace_id = cmd.trace_id
                    blocked.cost_ms = self.clock() - started
                    self._finalize(job, blocked)
                    return
            await self._rate_limit(acct.id)
            if job.done.done():
                return
            native_guard = getattr(cmd, '_xunjia_native_guard', None)
            try:
                bus.require_native_permission(native_guard)
            except bus.NativePermissionChanged:
                self._fail_job(job, 'GATE_BLOCKED', cmd.trace_id or '', 'Native send permission changed', reason='xunjia_native_permission_changed')
                return
            session = cmd.args["session"]
            native = session.split(":", 1)[1] if session.startswith(acct.id + ":") else session
            kind = "group" if native.startswith("g_") or native.endswith("@chatroom") else "private"
            out = bus.Message(account_id=acct.id, channel=acct.channel, session=bus.Session(acct.id, native, kind, name=native), dir="out",
                          type="text", text=cmd.args["text"], ts_ms=started, source="ui" if acct.channel == "qidian" else ("onebot" if acct.channel == "qq" else "chatlog"),
                          sender_id=acct.self_uid, sender_name=acct.self_nick, self=True, state="SENDING",
                          trace_id=cmd.trace_id, idempotency_key=cmd.idempotency_key)
            r = self.store.ingest(out, now_ms=started)          # 出向先落库(经 store.ingest,先 upsert sessions)
            job.msg_id = r.id
            job.native_inflight = acct.channel == "wechat" or bus.qidian_claim.trusted(cmd)
            try:
                with bus.timing_context(cmd.trace_id, acct.id), bus.timing_span("collector.native.send"), bus.native_send_guard(native_guard), bus.qidian_claim.executing(cmd):
                    res = await adapter.send(acct, cmd)         # 点完即返回、让出队列
            except bus.NativePermissionChanged:
                self.store.mark_out_state(job.msg_id, 'FAILED')
                self._fail_job(job, 'GATE_BLOCKED', cmd.trace_id or '', 'Native send permission changed', reason='xunjia_native_permission_changed')
                return
            finally:
                if job.native_inflight:
                    job.native_inflight = False
                    if job.done.done():
                        self._jobs.pop(cmd.trace_id, None)
            if bus.qidian_claim.trusted(cmd):
                if res.data.get("action_native_id") is not None:
                    self.store.record_qidian_action(cmd.trace_id, res.data["action_native_id"], res.data["action_occurred_at"])
                elif res.data.get("action_tapped_at") is not None:
                    self.store.record_qidian_tap(cmd.trace_id, res.data["action_tapped_at"])
            if (acct.channel == "wechat" and res.source == "chatlog"
                    and isinstance(res.data.get("ext_msg_id"), str) and res.data["ext_msg_id"]):
                job.native_ext_msg_id = res.data["ext_msg_id"]
            if acct.channel == "wechat":
                reason = res.data.get("native_confirmation_reason")
                if isinstance(reason, str) and reason in (
                        "confirmed", "confirm_timeout", "identity_changed", "anchor_changed",
                        "ambiguous_candidate", "invalid_snapshot", "read_failed"):
                    job.native_confirmation_reason = reason
            if not res.ok:
                code = res.code if res.code in ("NOT_READY", "GATE_BLOCKED", "LOGIN_REQUIRED", "TARGET_NOT_FOUND") else "SEND_FAILED"
                explicit_not_attempted = (res.data.get("native_action_attempted") is False and res.error is not None
                                          and isinstance(res.error.reason, str) and bool(res.error.reason.strip())
                                          and res.error.reason != "send_outcome_unknown")
                uncertain_readback = acct.channel == "wechat" and code == "SEND_FAILED" and not explicit_not_attempted
                if uncertain_readback:
                    res.error = bus.CommandError(res.error.message if res.error else "发送结果未知；请核对原会话，禁止自动补发",
                                             reason="send_outcome_unknown", retryable=False, needs_human=True,
                                             details=res.error.details if res.error else [])
                if job.msg_id:
                    self.store.mark_out_state(job.msg_id, "UNCONFIRMED" if uncertain_readback else "FAILED")
                # 适配器给出的明确不可重试码(NOT_READY / GATE_BLOCKED / LOGIN_REQUIRED)不得抹成 SEND_FAILED:
                # 抹掉后上层按「可重试」处理,而规格要的是明确告诉人「现在不能发」(05 §2.4.7 / §2.5.4)。
                retryable, needs_human = bus.RESULT_CODES.get(code, (True, False))
                self._finalize(job, bus.CommandResult(ok=False, code=code, trace_id=cmd.trace_id, source=res.source, data=res.data,
                                                  error=(res.error or bus.CommandError("发送动作失败", retryable=retryable, needs_human=needs_human)),
                                                  cost_ms=self.clock() - started))
                return
            self._last_send_ms[acct.id] = self.clock()
            # 队列外等确认:不 await,让消费者立刻取下一条
            task = bus.asyncio.create_task(self._confirm(job, native, started, res.source or "qidian_db"), name=f"confirm:{cmd.trace_id}")
            self._confirm_tasks.add(task)
            task.add_done_callback(self._confirm_tasks.discard)
            return
        res = await adapter.execute(acct, cmd)
        res.cost_ms = self.clock() - started
        self._finalize(job, res)

    async def _rate_limit(self, account_id: str) -> None:
        last = self._last_send_ms.get(account_id)
        if last is None:
            return
        gap = self.cfg.bus.send_min_interval_ms + self.random.randint(0, self.cfg.bus.send_rand_extra_ms)
        wait = last + gap - self.clock()
        if wait > 0:
            await bus.asyncio.sleep(wait / 1000)

    async def _confirm(self, job: _Job, native_id: str, started: int, source: str) -> None:
        with bus.timing_context(job.cmd.trace_id, job.acct.id), bus.timing_span("collector.native.confirm"):
            await self._confirm_guarded(job, native_id, started, source)

    async def _confirm_guarded(self, job: _Job, native_id: str, started: int, source: str) -> None:
        # 🔴 这一路是 `create_task` 出去的,**不在 `_consume` 的兜底里**:确认窗内的写(加速 poll 的
        # `ingest` / `mark_out_state`)若因盘满抛 `DiskFullError` 而没人接,`job.done` 永远不完成 ⇒
        # `submit` 只能等到 `asyncio.TimeoutError` 回 `TIMEOUT`(**retryable=true**),又成了 §2.8.8 禁止的自动重试。
        try:
            await self._confirm_loop(job, native_id, started, source)
        except bus.DiskFullError as e:
            bus.log.error("bus 确认窗磁盘满 account=%s: %s", job.acct.id, e.message)
            self._fail_job(job, "DISK_FULL", job.cmd.trace_id or "", e.message, reason="disk_full", retryable=False, needs_human=True)
        except bus.asyncio.CancelledError:
            raise
        except Exception:
            bus.log.exception("Confirmation task failed trace=%s", job.cmd.trace_id)
            if not self._finish_interrupted_wechat(job, 'Send outcome is unknown; manual review required'):
                self._finalize(job, bus.CommandResult(ok=False, code="INTERNAL", trace_id=job.cmd.trace_id or "", error=bus.CommandError("Send outcome is unknown; manual review required", reason="confirmation_error", needs_human=True)))

    async def _confirm_loop(self, job: _Job, native_id: str, started: int, source: str) -> None:
        cmd, acct = job.cmd, job.acct
        timeout = self.cfg.confirm_timeout_ms(acct.channel)
        interval = {"qidian": self.cfg.qidian.confirm_poll_interval_ms,
                    "wechat": self.cfg.wechat_adapter.confirm_poll_interval_ms}.get(acct.channel, 1000) / 1000
        deadline = self.clock() + timeout
        while True:
            if job.done.done():
                return
            st = self.store.message_state(job.msg_id) if job.msg_id else None
            if bus.qidian_claim.trusted(cmd):
                proof = self.store.qidian_action_proof(cmd.trace_id)
                if proof:
                    self._finalize(job, bus.CommandResult(True, "DELIVERED", cmd.trace_id, data=proof, source="qidian_db"),
                                   confirmed_by="qidian_action", confirm_ms=self.clock())
                    return
                st = None
            if st and st["state"] == "DELIVERED":
                self._finalize(job, bus.CommandResult(ok=True, code="DELIVERED", trace_id=cmd.trace_id, source=source,
                                                  data={"message_id": job.msg_id, "ext_msg_id": st["ext_msg_id"], "confirmed_by": st["confirmed_by"]},
                                                  cost_ms=self.clock() - started), confirmed_by=st["confirmed_by"], confirm_ms=st["confirmed_ms"])
                return
            if self.clock() >= deadline:
                break
            if acct.channel in ("qidian", "wechat"):
                # 窗内每 confirm_poll_interval_ms 投一轮「只查目标会话」的加速 poll
                # (企点 06 §2.9.5;微信 05 §2.4.4 ⑦「发送确认期把 5 s 加密到 1 s」)
                try:
                    self._queue(acct.id).put_nowait((acct, [native_id]))
                except bus.asyncio.QueueFull:
                    pass  # Normal backpressure: the regular poller still supplies readback.
            await bus.asyncio.sleep(interval)
        wechat = acct.channel == "wechat"
        if job.msg_id:
            self.store.mark_out_state(job.msg_id, "UNCONFIRMED")
        if wechat:
            self._finalize(job, bus.CommandResult(ok=False, code="SEND_FAILED", trace_id=cmd.trace_id, source=source,
                                              error=bus.CommandError("发送动作已调用，但未在确认窗口读回；请核对会话，禁止自动补发", reason="send_outcome_unknown", retryable=False, needs_human=True), cost_ms=self.clock() - started))
        else:
            self._finalize(job, bus.CommandResult(ok=False, code="SEND_CALLED_BUT_UNCONFIRMED", trace_id=cmd.trace_id, source=source,
                                              data={"message_id": job.msg_id}, error=bus.CommandError("已发出,期限内未读回确认(待核)"),
                                              cost_ms=self.clock() - started))

    # ------------------------------------------------------------------ 收尾:结果落库 + 幂等终态 + 事件
    def _finalize(self, job: _Job, res: CommandResult, *, confirmed_by: Optional[str] = None,
                  confirm_ms: Optional[int] = None, release_claim: bool = False) -> None:
        if job.done.done():
            return
        cmd, acct = job.cmd, job.acct
        now = self.clock()
        if acct.channel == "wechat" and job.native_ext_msg_id:
            res.data = {"message_id": job.msg_id, "ext_msg_id": job.native_ext_msg_id, "confirmed_by": None, **res.data}
        if acct.channel == "wechat" and job.msg_id:
            res.data = {key: value for key, value in res.data.items() if key != "native_confirmation_reason"}
            if job.native_confirmation_reason is not None:
                res.data["native_confirmation_reason"] = job.native_confirmation_reason
        err = res.error
        self.store.finish_command(trace_id=cmd.trace_id, ok=res.ok, code=res.code, data=bus.json_safe(res.data), cost_ms=res.cost_ms, source=res.source,
                                  error_message=err.message if err else None, retryable=err.retryable if err else None,
                                  needs_human=err.needs_human if err else None, confirmed_by=confirmed_by, confirm_ms=confirm_ms, now_ms=now)
        bus.timing_event("collector.command.result", status=res.code, trace_id=cmd.trace_id, account_id=acct.id)
        if cmd.idempotency_key:
            self._inflight.pop((acct.id, cmd.idempotency_key), None)
            unknown = err is not None and err.reason == "send_outcome_unknown"
            if release_claim or (not unknown and err is not None and err.needs_human):
                self.store.idem_delete(acct.id, cmd.idempotency_key)   # needs_human 不落 DONE(06 §9)
            # B-08:留 SENDING,下次同 key 先 confirm_probe
            elif unknown or res.code != "SEND_CALLED_BUT_UNCONFIRMED":
                self.store.idem_finish(account_id=acct.id, key=cmd.idempotency_key, status="DONE", result_code=res.code, now_ms=now)
        self.events.emit("command_done", payload={"trace_id": cmd.trace_id, "code": res.code, "cost_ms": res.cost_ms, "ok": res.ok},
                         account_id=acct.id, channel=acct.channel, trace_id=cmd.trace_id, now_ms=now)
        job.done.set_result(res)


# Bind after defining the class so either module can be imported first.
# Runtime hooks read the public module each time, including after an await.
from . import bus
from .bus import CommandResult, _Job
