"""bus(指令总线,02 §2.2.2)—— 登录门 → 参数校验(R6-48)→ 幂等三态 → 安全闸(gate.py:白名单 + 出口词表 + 自定义闸)→ 每账号串行队列 → 执行 → 队列外等确认(R6-38)→ 审计。

未落地(留给后续里程碑):broadcast、工作流触发、邮件入口的键改写。
"""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Optional

from ..adapters.base import Account, Adapter
from ..config import AgentConfig
from ..events import Events
from ..ids import ulid
from ..maintenance import DiskFullError
from ..models import Command, CommandError, CommandResult, RESULT_CODES, Message, Session, json_safe
from ..settings_secrets import redact as redact_secrets
from ..store import Store
from ..timing import timing_context, timing_event, timing_span
from .validate import canonical_args_hash, validate_args
from .native_guard import NativePermissionChanged, native_send_guard, require_native_permission
from . import qidian_claim

log = logging.getLogger("qtrade.bus")

LOGIN_PHASE_STATES = frozenset({"login_required", "logging_in"})
# 02 §2.2.2 登录门:登录阶段允许的 op(操作对象是屏幕不是业务)
ALLOWED_IN_LOGIN_PHASE = frozenset({"screenshot", "get_state", "stream_touch", "stream_key", "stream_text", "stream_scroll", "login", "prompt", "login_cancel"})


def redact_args(args: dict[str, Any]) -> dict[str, Any]:
    """P-11:args.text 入库前替换为 {text_sha8, text_len};密钥类键(**任意层级**,判定同 ``settings_secrets.is_secret``)擦成 ***。

    返回新对象、不改入参:它只作用于落 ``commands.args_json`` 的副本;交给执行体的 ``cmd.args`` 与幂等
    ``canonical_args_hash(cmd.args)`` 用的都是脱敏前的原值(backend-sec-2 核过,语义不变)。
    """
    out = redact_secrets(args)
    if isinstance(out.get("text"), str):
        t = out.pop("text")
        out["text_sha8"] = hashlib.sha256(t.encode("utf-8")).hexdigest()[:8]
        out["text_len"] = len(t)
    return out


def _err_result(code: str, trace_id: str, error: CommandError, **kw) -> CommandResult:
    retryable, needs_human = RESULT_CODES.get(code, (False, False))
    error.retryable = error.retryable or retryable
    error.needs_human = error.needs_human or needs_human
    return CommandResult(ok=False, code=code, trace_id=trace_id, error=error, **kw)


def _wechat_unknown(trace_id, message):
    return CommandResult(ok=False, code="SEND_FAILED", trace_id=trace_id, source="chatlog",
                         error=CommandError(message, reason="send_outcome_unknown", retryable=False, needs_human=True))


@dataclass
class _Job:
    cmd: Command
    acct: Account
    done: "asyncio.Future[CommandResult]"
    msg_id: Optional[str] = None      # send_* 的 SENDING 行
    native_ext_msg_id: Optional[str] = None
    native_confirmation_reason: Optional[str] = None
    native_inflight: bool = False


from .command_execute import CommandExecution


class Bus(CommandExecution):
    supports_xunjia_v22_guard = True
    def __init__(self, *, store: Store, events: Events, adapters: dict[str, Adapter], cfg: AgentConfig, clock=None, gate=None):
        self.store, self.events, self.adapters = store, events, adapters
        self.cfg = cfg
        self.gate = gate                              # gate.Gate;None = 不装闸(仅旧测试)
        self.clock = clock or (lambda: int(time.time() * 1000))
        self._queues: dict[str, asyncio.Queue] = {}
        self._consumers: dict[str, asyncio.Task] = {}
        self._inflight: dict[tuple[str, str], asyncio.Future] = {}
        self._last_send_ms: dict[str, int] = {}
        self._confirm_tasks: set[asyncio.Task] = set()
        self._jobs: dict[str, _Job] = {}
        self._executing: set[str] = set()
        self._accepting = True
        self.random = random.Random()

    def account_quiescent(self, account_id: str) -> bool:
        """No queued/native/confirmation job remains for this physical account slot."""
        return account_id not in self._executing and not any(
            job.cmd.account_id == account_id for job in self._jobs.values())

    async def wait_quiescent(self) -> None:
        """Wait for accepted work to finish without cancelling or settling it.

        The application keeps adapters and Store alive during this wait; close
        retains its separate, explicit shutdown-result settlement semantics.
        """
        while (self._executing or self._jobs or self._confirm_tasks
               or any(not q.empty() for q in self._queues.values())):
            await asyncio.sleep(.05)

    def request_stop(self) -> None:
        """Reject unstarted business work without cancelling active execution."""
        self._accepting = False
        for q in self._queues.values():
            for _ in range(q.qsize()):
                item = q.get_nowait()
                try:
                    if isinstance(item, _Job):
                        self._finalize(item, _err_result("NOT_READY", item.cmd.trace_id or "",
                            CommandError("Agent stopped before execution", reason="bus_stopping")), release_claim=True)
                    else:
                        # Readback polls belong to already executing sends.
                        q.put_nowait(item)
                finally:
                    q.task_done()

    # ------------------------------------------------------------------ 队列
    def _queue(self, account_id: str) -> asyncio.Queue:
        q = self._queues.get(account_id)
        if q is None:
            q = self._queues[account_id] = asyncio.Queue(maxsize=self.cfg.bus.queue_max_per_account)
            self._consumers[account_id] = asyncio.create_task(self._consume(account_id, q), name=f"bus:{account_id}")
        return q

    # ------------------------------------------------------------------ 入口
    def _load_account(self, account_id: str) -> Optional[Account]:
        row = self.store.get_account(account_id)
        if row is None:
            return None
        return Account(id=row["id"], channel=row["channel"], state=row["state"], self_uid=row.get("self_uid"),
                       self_nick=row.get("self_nick"), state_code=row.get("state_code"), app_version=row.get("runtime_app_version"))

    def _confirmed_wechat_replay(self, acct: Account, idem: dict[str, Any]) -> Optional[CommandResult]:
        if acct.channel != "wechat":
            return None
        # A short transaction gives all connections the same identity/evidence snapshot; no rows are written.
        with self.store._tx():
            m = self.store.confirmed_outbound_for_trace(idem["trace_id"])
            if not m or m["account_id"] != acct.id or not m["ext_msg_id"] or m["confirmed_by"] != "chatlog":
                return None
            if idem["status"] == "DONE":
                current = self._load_account(acct.id)
                original = self.store.get_command(idem["trace_id"])
                key = self.store.idem_get(acct.id, idem["idem_key"])
                if (current is None or current.channel != "wechat" or current.self_uid != acct.self_uid
                        or not original or not key or key["status"] == "IDENTITY_FENCED"
                        or original["account_id"] != acct.id or original["idempotency_key"] != idem["idem_key"]
                        or key["trace_id"] != idem["trace_id"] or m["trace_id"] != idem["trace_id"]
                        or original["op"] != idem["op"] or key["op"] != idem["op"] or key["args_hash"] != idem["args_hash"]
                        or not (idem["identity_epoch"] == key["identity_epoch"] == original["identity_epoch"] == m["identity_epoch"])
                        or m["channel"] != "wechat" or m["source"] != "chatlog" or m["dedup_kind"] != "native"):
                    return None
            return CommandResult(ok=True, code="IDEMPOTENT_REPLAY", trace_id=idem["trace_id"],
                                 data={"message_id": m["id"], "ext_msg_id": m["ext_msg_id"], "confirmed_by": m["confirmed_by"]},
                                 source=m["source"])

    async def submit(self, cmd: Command) -> CommandResult:
        """同步语义:等到确认结束(或超时)才返回;等待期间不占账号队列(R6-38)。"""
        cmd.trace_id = cmd.trace_id or ulid()
        cmd.submitted_at_ms = cmd.submitted_at_ms or self.clock()
        tid = cmd.trace_id
        if cmd.origin.actor.startswith(qidian_claim.PREFIX) and not qidian_claim.trusted(cmd):
            return _err_result("INVALID_ARGS", tid, CommandError("Reserved native command origin", reason="untrusted_origin"))
        if not self._accepting:
            return _err_result("NOT_READY", tid, CommandError("Agent is stopping", reason="bus_stopping"))
        acct = self._load_account(cmd.account_id)
        if acct is None:
            return _err_result("TARGET_NOT_FOUND", tid, CommandError(f"账号不存在:{cmd.account_id}"))
        adapter = self.adapters.get(acct.channel)
        if acct.channel == "qidian" and cmd.idempotency_key:
            originals = self.store.qidian_claims(acct.id, cmd.idempotency_key)
            if originals:
                original = originals[0]
                trace = original["trace_id"]
                epoch = self.store.native_identity(acct.id).get("epoch", 0)
                if (len(originals) == 1 and qidian_claim.trusted(cmd)
                        and original["identity_epoch"] == epoch and original["origin_actor"] == cmd.origin.actor):
                    proof = self.store.qidian_action_proof(trace)
                    if proof:
                        return CommandResult(True, "IDEMPOTENT_REPLAY", trace, data=proof, source="qidian_db")
                return _err_result("SEND_FAILED", trace, CommandError(
                    "Original native action requires verification", reason="send_outcome_unknown", needs_human=True))
        if adapter is None:
            return _err_result("NOT_READY", tid, CommandError(f"通道 {acct.channel} 适配器未加载"))
        if cmd.op not in adapter.capabilities:
            return _err_result("UNSUPPORTED", tid, CommandError(f"{acct.channel} 不支持 {cmd.op}"))

        # 登录门(D-2):登录阶段只放屏幕类;IM 写类直接 LOGIN_REQUIRED,不排队、不写 idempotency、不写 SENDING 行;
        # B-30(R6-51 收口):留痕 —— commands 行 status='failed'、started_ms IS NULL(没进队列)+ command_results
        if acct.state in LOGIN_PHASE_STATES and cmd.op not in ALLOWED_IN_LOGIN_PHASE:
            res = _err_result("LOGIN_REQUIRED", tid, CommandError("账号处于登录阶段,需人工完成登录", reason=acct.state_code or acct.state),
                              state_before=acct.state, state_after=acct.state)
            now = self.clock()
            self._record_rejection(cmd, acct, tid, cmd.idempotency_key, now, "LOGIN_REQUIRED", res.error, needs_human=True)
            self.events.emit("command_done", payload={"trace_id": tid, "code": "LOGIN_REQUIRED", "cost_ms": 0, "ok": False},
                             account_id=acct.id, channel=acct.channel, trace_id=tid, now_ms=now)
            return res

        # 参数校验(02 §3.10 + R6-48):失败不进 commands、不占幂等键
        err = validate_args(cmd.op, cmd.args)
        if err is not None:
            return _err_result("INVALID_ARGS", tid, err)

        # 幂等三态(C.4.3)
        key = cmd.idempotency_key
        now = self.clock()
        if key:
            args_hash = canonical_args_hash(cmd.args)
            row = self.store.idem_get(acct.id, key)
            if row is not None:
                if qidian_claim.trusted(cmd) or row.get("expires_ms") == qidian_claim.RETAIN_KEY:
                    return _err_result("SEND_FAILED", row["trace_id"], CommandError(
                        "Original command has no matching action proof", reason="send_outcome_unknown", needs_human=True))
                if row["op"] != cmd.op or row["args_hash"] != args_hash:
                    return _err_result("INVALID_ARGS", tid, CommandError("幂等键已被使用且参数不同", reason="idempotency_args_mismatch"))
                if row["status"] == "DONE":
                    confirmed = self._confirmed_wechat_replay(acct, row)
                    if confirmed is not None:
                        return confirmed
                    prev = self.store.get_command_result(row["trace_id"]) or {}
                    error = None if prev.get("ok") else CommandError(prev.get("error_message") or "Previous execution failed", retryable=bool(prev.get("error_retryable")), needs_human=bool(prev.get("error_needs_human")))
                    return CommandResult(ok=bool(prev.get("ok")), code="IDEMPOTENT_REPLAY", trace_id=row["trace_id"], data=prev.get("data", {}),
                                         cost_ms=0, source=prev.get("source"), error=error)
                if row["status"] == "SENDING":
                    fut = self._inflight.get((acct.id, key))
                    if fut is not None:
                        try:
                            res = await asyncio.wait_for(asyncio.shield(fut), timeout=cmd.timeout_ms / 1000)
                        except asyncio.TimeoutError:
                            return _err_result("TIMEOUT", tid, CommandError("同键指令仍在执行", reason="inflight"))
                        return CommandResult(ok=res.ok, code="IDEMPOTENT_REPLAY", trace_id=res.trace_id, data=res.data, source=res.source, error=res.error)
                    row = dict(row, status="ABANDONED")
                if row["status"] == "ABANDONED":
                    if acct.channel == "wechat":
                        # A crashed send may already have reached WeChat. Only the original trace can prove it.
                        confirmed = self._confirmed_wechat_replay(acct, row)
                        if confirmed is not None:
                            self.store.backfill_confirm_from_message(row["trace_id"])
                            self.store.idem_finish(account_id=acct.id, key=key, status="DONE", result_code="DELIVERED", now_ms=now)
                            return confirmed
                        return _wechat_unknown(row['trace_id'], '上次发送结果尚未确认；请核对原会话，禁止自动补发')
                    if await adapter.confirm_probe(acct, cmd):        # 上次其实已发(只查本库:出向行是否已被 ingest 合并成 DELIVERED)
                        self.store.idem_finish(account_id=acct.id, key=key, status="DONE", result_code="DELIVERED", now_ms=now)
                        # B-08:command_results.confirmed_by 由 probe 回填——回填到**首次**那条 trace(从 messages.confirmed_by 派生,code 不改写)
                        m = self.store.backfill_confirm_from_message(row["trace_id"])
                        data = {"message_id": m["id"], "ext_msg_id": m["ext_msg_id"], "confirmed_by": m["confirmed_by"]} if m else {}
                        return CommandResult(ok=True, code="IDEMPOTENT_REPLAY", trace_id=row["trace_id"], data=data, source=m.get("source") if m else None)
                    self.store.idem_delete(acct.id, key)
            if not self.store.idem_claim(account_id=acct.id, key=key, op=cmd.op, args_hash=args_hash, trace_id=tid, now_ms=now,
                                         ttl_days=self.cfg.bus.idempotency_ttl_days,
                                         **({"retain_key":True} if qidian_claim.trusted(cmd) else {})):
                return _err_result("INVALID_ARGS", tid, CommandError("幂等键并发冲突", reason="idempotency_race"))

        # 安全闸(02 §2.2.2 七段流水第四段;§6 四件套之「对象校验 + 出口词表 + 自定义闸」):幂等之后、路由之前;命中 GATE_BLOCKED
        # 留痕 commands failed + command_results;幂等行删掉(闸是可配置的,人改白名单/词表后原键重发应能过)
        if self.gate is not None:
            row = self.store.get_account(acct.id) or {"id": acct.id, "settings_json": "{}"}
            gerr = self.gate.check(row, cmd.op, cmd.args)
            if gerr is not None:
                res = _err_result("GATE_BLOCKED", tid, gerr, state_before=acct.state, state_after=acct.state)
                self._record_rejection(cmd, acct, tid, key, now, "GATE_BLOCKED", gerr, needs_human=False)
                if key:
                    self.store.idem_delete(acct.id, key)
                self.events.emit("command_done", payload={"trace_id": tid, "code": "GATE_BLOCKED", "cost_ms": 0, "ok": False, "reason": gerr.reason},
                                 account_id=acct.id, channel=acct.channel, trace_id=tid, now_ms=now)
                return res

        self._record_command(cmd, acct, tid, key, now)
        job = _Job(cmd=cmd, acct=acct, done=asyncio.get_running_loop().create_future())
        self._jobs[tid] = job
        job.done.add_done_callback(lambda _: self._jobs.pop(tid, None) if not job.native_inflight else None)
        if key:
            self._inflight[(acct.id, key)] = job.done
        if not self._accepting:
            self._finalize(job, _err_result("NOT_READY", tid,
                CommandError("Agent stopped before execution", reason="bus_stopping")), release_claim=True)
            return job.done.result()
        q = self._queue(acct.id)
        if q.full():
            res = _err_result("RATE_LIMITED", tid, CommandError("账号队列已满", reason="queue_full"))
            if qidian_claim.trusted(cmd):
                res.data.update(native_action_attempted=False, reason="queue_full")
            self._finalize(job, res, release_claim=True)
            return job.done.result()
        q.put_nowait(job)
        try:
            return await asyncio.wait_for(asyncio.shield(job.done), timeout=cmd.timeout_ms / 1000 + self.cfg.confirm_timeout_ms(acct.channel) / 1000)
        except asyncio.TimeoutError:
            if qidian_claim.trusted(cmd):
                cmd._qidian_deadline_closed = True
            if job.acct.channel == "wechat" and job.msg_id:
                self.store.mark_out_state(job.msg_id, "UNCONFIRMED")
                res = _wechat_unknown(tid, '等待发送结果超时；原生任务可能仍在执行，请核对原会话，禁止自动补发')
            else:
                res = _err_result("TIMEOUT", tid, CommandError("超过 timeout_ms"))
            self._finalize(job, res)
            return res

    def _record_rejection(self, cmd, acct, tid, key, now, code, error, *, needs_human):
        self._record_command(cmd, acct, tid, key, now)
        self.store.finish_command(trace_id=tid, ok=False, code=code, data={}, cost_ms=0, source=None,
                                  error_message=error.message, retryable=False, needs_human=needs_human,
                                  confirmed_by=None, confirm_ms=None, now_ms=now)

    def _record_command(self, cmd, acct, tid, key, now):
        self.store.insert_command(trace_id=tid, account_id=acct.id, op=cmd.op, args_json=json.dumps(redact_args(cmd.args), ensure_ascii=False),
                                  idempotency_key=key, confirm=cmd.confirm, timeout_ms=cmd.timeout_ms,
                                  transport=cmd.origin.transport, actor=cmd.origin.actor, ip=cmd.origin.ip, now_ms=now)
