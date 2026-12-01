from __future__ import annotations
import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Optional
from ..events import iso8601
from ..bus.validate import canonical_args_hash
from ..ids import ulid
from ..models import Command, CommandError, CommandResult, RESULT_CODES
from .codes import INGEST_ERROR, MAIL_WATERMARK_STALLED
from .fetcher import RawMail
from .parser import ParsedCommand, ParsedMail, parse_command_body
from .routes import MailRoute
from .sign import args_digest, receipt_canonical, sign_header

log = logging.getLogger("qtrade.mail.ingest")

IDEM_KEY_MAX = 128          # 02 `idempotency` 的 CHECK:改写加前缀后仍须 ≤128(99c C-01)


@dataclass
class PendingCommand:
    """已过三道闸、等着进总线的一条(``mail_inbox.status='ACCEPTED'``)。"""
    inbox_id: int
    command: Command
    route: MailRoute
    parsed: ParsedCommand
    reply_to: str
    in_reply_to: Optional[str]


@dataclass
class IngestResult:
    status: str
    inbox_id: Optional[int] = None
    reason: str = ""
    notes: list[str] = field(default_factory=list)


class ReceiptKeyUnavailable(ValueError):
    pass


class CommandReceipts:

    def _maybe_replay_receipt(self, inbox_id: int, first: dict[str, Any], parsed: ParsedMail) -> None:
        """第 2/3 层去重命中时的回执:仍按「重投多半是没收到回执」补一封(§2.5 第 4 层同义)。"""
        if self.sender is None or not first.get("req_id"):
            return
        route = self.routes.lookup(None, None)
        if route is None:
            return
        pc = ParsedCommand(ok=True, req_id=str(first.get("req_id") or ""),
                           account_id=str(first.get("account_id") or ""), op=str(first.get("op") or ""))
        self._send_receipt(inbox_id, route, parsed, pc, code="IDEMPOTENT_REPLAY", trace_id=first.get("trace_id"))

    # ------------------------------------------------------------------ 回执(§2.4.2)
    def _send_receipt(self, inbox_id: int, route: MailRoute, parsed: ParsedMail, pc: ParsedCommand, *,
                      code: str, ok: Optional[bool] = None, error: Optional[str] = None,
                      source: Optional[str] = None, message_id: Optional[str] = None,
                      cost_ms: int = 0, trace_id: Optional[str] = None, suffix: str = "") -> Optional[int]:
        if self.sender is None:
            return None
        try:
            receipt, now = self._prepare_receipt(inbox_id, route, parsed, pc, code=code, ok=ok, error=error,
                                                 source=source, message_id=message_id, cost_ms=cost_ms,
                                                 trace_id=trace_id, suffix=suffix)
        except ReceiptKeyUnavailable:
            log.warning("mail: receipt key unavailable for inbox %s", inbox_id)
            return None
        return self.ms.outbox_enqueue(**receipt, now_ms=now) if receipt is not None else None

    def _prepare_receipt(self, inbox_id, route, parsed, pc, *, code, ok=None, error=None,
                         source=None, message_id=None, cost_ms=0, trace_id=None, suffix=""):
        now = self.clock()
        if self.sender is None:
            return None, now
        retryable, needs_human = RESULT_CODES.get(code, (False, False))
        ok_flag = ok if ok is not None else code in ("OK", "DELIVERED", "IDEMPOTENT_REPLAY")
        executed_at = iso8601(now)
        values = {
            "指令ID": pc.req_id or "-", "账号": pc.account_id or "-", "操作": pc.op or "-",
            "会话": pc.session or "-", "送达状态": code, "结果": "成功" if ok_flag else "失败",
            "确认方式": source or "-", "消息ID": message_id or "-", "耗时毫秒": str(cost_ms),
            "追踪ID": trace_id or "-", "错误": error or "-",
            "可重试": "是" if retryable else "否", "需人工": "是" if needs_human else "否",
            "执行时间": executed_at, "签名": "-",
        }
        short = route.inbound.short_name_of(parsed.from_addr)
        key = route.inbound.hmac.get(short or "")
        if key is not None:
            canonical = receipt_canonical(req_id=pc.req_id, account_id=pc.account_id, op=pc.op,
                                          delivery_status=code, trace_id=trace_id or "-", executed_at=executed_at)
            try:
                secret = self.secret_of(key.secret_ref) if key.secret_ref else None
            except Exception:
                raise ReceiptKeyUnavailable() from None
            if not secret:
                raise ReceiptKeyUnavailable()
            values["签名"] = sign_header(canonical, secret)
        ctx = {"template_version": self.cfg.template_version, "account_id": pc.account_id,
               "op": pc.op, "req_id": pc.req_id, "result_code": code}
        return self.sender.prepare_receipt(route=route, to_addr=parsed.from_addr, ctx=ctx, values=values,
                                           inbox_id=inbox_id, in_reply_to=parsed.rfc_message_id,
                                           suffix=suffix), now

    # ------------------------------------------------------------------ 进总线
    @staticmethod
    def _command_payload(item):
        cmd = item.command
        return {"confirm": cmd.confirm, "timeout_ms": cmd.timeout_ms, "fingerprint": canonical_args_hash({
            "args": cmd.args, "session": item.parsed.session, "req_id": item.parsed.req_id, "account_id": cmd.account_id,
            "op": cmd.op, "idempotency_key": cmd.idempotency_key, "from_addr": item.reply_to,
            "in_reply_to": item.in_reply_to, "route_id": item.route.id, "trace_id": cmd.trace_id,
            "confirm": cmd.confirm, "timeout_ms": cmd.timeout_ms,
        })}

    def admit_command(self, item, *, approved=None, legacy=False):
        item.command.trace_id = item.command.trace_id or ulid()
        epoch = self.store.native_identity(item.command.account_id).get("epoch", 0)
        return self.ms.admit_command(item.inbox_id, trace_id=item.command.trace_id, epoch=epoch,
                                     payload=self._command_payload(item), approved=approved, legacy=legacy,
                                     now_ms=self.clock())

    def _pending_item(self, row):
        from .command_validation import stored_command_args, stored_mail

        account = self.store.get_account(row["account_id"]) if row["account_id"] else None
        route = next((r for r in self.routes.routes if r.id == row["route_id"]), None)
        if (account is None or not account["enabled"] or account["deleted_ms"] or route is None
                or not route.enabled or not route.inbound.enabled or route.mailbox_key != row["mailbox"]
                or not route.covers(row["account_id"], account["channel"])
                or row["from_addr"] not in {addr.strip().lower() for addr in route.inbound.allowed_senders}
                or (route.inbound.require_signature and row["sig_ok"] != 1)
                or (row["sig_ok"] == 1 and route.inbound.short_name_of(row["from_addr"]) is None)):
            return None
        identity = self.store.native_identity(row["account_id"])
        snapshot = row["payload_json"]
        if snapshot is not None and row["dispatch_epoch"] != identity.get("epoch", 0):
            return None
        if snapshot is None and identity.get("epoch") and identity.get("changed_ms", float("inf")) >= row["received_ms"]:
            # Pre-migration accepted messages carry no binding to the previous login.
            return None
        rebuilt = stored_command_args(row, self.cfg.template_in, self.catalog, self, parse_command_body)
        if rebuilt is None:
            return None
        pc, cap, args = rebuilt
        parsed = stored_mail(row)
        if (row["body_text"] is None or parsed.body_sha256 != row["body_sha256"]
                or (pc.req_id, pc.op, pc.account_id) != (row["req_id"], row["op"], row["account_id"])
                or (pc.channel and pc.channel != account["channel"])
                or pc.op not in self.catalog.expand_allow_ops(route.inbound.allow_ops)
                or (cap.danger and row["confirm_expires_ms"] is None)
                or (row["confirm_expires_ms"] is not None and args_digest(args) != row["args_digest"])):
            return None
        cmd = self._build_command(pc, args, row["idempotency_key"], parsed, cap)
        if not cmd.idempotency_key:
            return None
        cmd.trace_id = row["trace_id"]
        item = PendingCommand(row["id"], cmd, route, pc, parsed.from_addr, parsed.rfc_message_id)
        if snapshot is not None:
            payload = json.loads(snapshot)
            cmd.confirm, cmd.timeout_ms = payload["confirm"], payload["timeout_ms"]
            if self._command_payload(item) != payload:
                return None
        return item

    @property
    def pending(self) -> list[PendingCommand]:
        """Read the durable queue even after reloading the service."""
        return [item for row in self.ms.accepted_commands() if (item := self._pending_item(row)) is not None]

    @staticmethod
    def _receipt_result(result):
        return {"ok": result.ok, "code": result.code, "trace_id": result.trace_id, "source": result.source,
                "message_id": (result.data or {}).get("message_id"), "cost_ms": result.cost_ms,
                "error": result.error.message if result.error else None}

    async def _result_for(self, row, item, bus):
        cmd = item.command
        trace = cmd.trace_id
        submitted = self.store.get_command(trace)
        idem = self.store.idem_get(cmd.account_id, cmd.idempotency_key)
        if submitted is None and idem is not None:
            # Older ACCEPTED rows did not persist the bus trace before submit.
            if (idem["op"], idem["args_hash"]) != (cmd.op, canonical_args_hash(cmd.args)):
                self.ms.reject_queued_command(row["id"], "queued_command_result_identity_mismatch")
                return None
            trace = idem["trace_id"]
            submitted = self.store.get_command(trace)
        if submitted is not None:
            if (submitted["account_id"], submitted["op"], submitted["idempotency_key"],
                    submitted["origin_transport"], submitted["origin_actor"]) != (
                    cmd.account_id, cmd.op, cmd.idempotency_key, cmd.origin.transport, cmd.origin.actor):
                self.ms.reject_queued_command(row["id"], "queued_command_result_identity_mismatch")
                return None
            recorded = self.store.get_command_result(trace)
            if recorded is None:
                return None
            error = CommandError(recorded["error_message"]) if recorded.get("error_message") else None
            return CommandResult(bool(recorded["ok"]), recorded["code"], trace, recorded["data"],
                                 recorded["cost_ms"], recorded["source"], error=error)
        if idem is not None or row["command_id"] is not None:
            self.ms.note_unverified_result(row["id"])
            return None
        if self.ms.claim_command(row["id"], cmd.trace_id):
            try:
                return await bus.submit(cmd)
            except Exception:
                self.ms.release_unsubmitted_command(row["id"], cmd.trace_id)
                raise
        return None

    async def _dispatch_one(self, row, bus):
        item = self._pending_item(row)
        if item is None:
            if row["command_id"] is not None or row["result_json"] is not None:
                self.ms.note_unverified_result(row["id"])
                self.ms.defer_command(row["id"], self.clock() + 1000)
            else:
                self.ms.reject_queued_command(row["id"], "queued_command_authorization_unavailable")
            return None
        if row["payload_json"] is None:
            if not self.admit_command(item, legacy=True):
                return None
            row = self.ms.accepted_command(row["id"])
        result = None
        if row["result_json"] is None:
            result = await self._result_for(row, item, bus)
            if result is None:
                self.ms.defer_command(row["id"], self.clock() + 1000)
                return None
            receipt_result = self._receipt_result(result)
            if not self.ms.remember_command_result(row["id"], receipt_result):
                return None
        else:
            receipt_result = json.loads(row["result_json"])
        receipt, now = None, self.clock()
        if item.command.confirm:
            parsed = ParsedMail(rfc_message_id=item.in_reply_to, from_addr=item.reply_to, to_addrs="",
                                subject="", date_ms=None, body_text="")
            suffix = ":result" if row["confirm_expires_ms"] is not None else ""
            receipt, now = await asyncio.to_thread(self._prepare_receipt, item.inbox_id, item.route, parsed,
                                                   item.parsed, suffix=suffix, **receipt_result)
        self.ms.complete_queued_command(row["id"], receipt_result, skipped=not item.command.confirm,
                                        receipt=receipt, now_ms=now)
        return result

    async def dispatch(self, bus: Any) -> list[CommandResult]:
        """把 ``ACCEPTED`` 的逐条投总线;拿到 ``CommandResult`` 后落 ``DONE`` 并发回执。

        D-2(§2.8 末):账号在登录阶段时 bus 立即回 ``LOGIN_REQUIRED``(``needs_human``),**不排队**;
        回执马上发出(``需人工：是``),``mail_inbox.status=DONE``。
        """
        out: list[CommandResult] = []
        async with self.ms.dispatch_lock:
            for row in self.ms.accepted_commands(now_ms=self.clock()):
                try:
                    result = await self._dispatch_one(row, bus)
                except Exception as error:
                    log.warning("mail: deferred inbox %s (%s)", row["id"], type(error).__name__)
                    self.ms.defer_command(row["id"], self.clock() + 1000)
                    continue
                if result is not None:
                    out.append(result)
        return out

    # ------------------------------------------------------------------ §5 毒邮件隔离
    def _isolate(self, mail: RawMail, err: Exception) -> None:
        """照 ibquote ``process_uid``:第 1 次抛出(暂态给一次免费重试);第 2 次落 ``INGEST_ERROR`` 留痕行并推进水位;

        第 3 次 → ``MAIL_WATERMARK_STALLED`` 告警。计数落库 ``fail_count``(进程重启不归零)。
        """
        row = (self.ms.inbox_by_uidl(mail.mailbox, mail.uidl) if mail.uidl
               else self.ms.inbox_by_uid(mail.mailbox, mail.folder, mail.uidvalidity, mail.uid or 0))
        if row is None:
            self.ms.inbox_insert(
                mailbox=mail.mailbox, protocol=mail.protocol, folder=mail.folder, uid=mail.uid,
                uidvalidity=mail.uidvalidity, uidl=mail.uidl,
                rfc_message_id=f"ingest-error-{mail.mailbox}-{mail.folder}-{mail.uid or mail.uidl}",
                from_addr="", subject="", received_ms=self.clock(), size_bytes=mail.size_bytes,
                body_sha256=f"ingest-error-{mail.uid or mail.uidl}", status=INGEST_ERROR,
                reason=f"ingest_error:{type(err).__name__}", fail_count=1)
            return
        n = self.ms.inbox_fail_bump(int(row["id"]))
        self._finish(int(row["id"]), INGEST_ERROR, f"ingest_error:{type(err).__name__}")
        if n >= 3:
            self._alert(MAIL_WATERMARK_STALLED, subject=f"mailbox:{mail.mailbox}",
                        evidence={"fail_count": n, "uid": mail.uid, "uidl": mail.uidl})
