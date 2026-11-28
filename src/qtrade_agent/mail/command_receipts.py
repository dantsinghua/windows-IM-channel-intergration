from __future__ import annotations
import logging
from dataclasses import dataclass, field
from typing import Any, Optional
from ..events import iso8601
from ..models import Command, CommandResult, RESULT_CODES
from .codes import DONE, INGEST_ERROR, MAIL_WATERMARK_STALLED, RECEIPT_SKIPPED
from .fetcher import RawMail
from .parser import ParsedCommand, ParsedMail
from .routes import MailRoute
from .sign import receipt_canonical, sign_header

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
        retryable, needs_human = RESULT_CODES.get(code, (False, False))
        ok_flag = ok if ok is not None else code in ("OK", "DELIVERED", "IDEMPOTENT_REPLAY")
        now = self.clock()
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
            values["签名"] = sign_header(canonical, self.secret_of(key.secret_ref))
        ctx = {"template_version": self.cfg.template_version, "account_id": pc.account_id,
               "op": pc.op, "req_id": pc.req_id, "result_code": code}
        return self.sender.enqueue_receipt(route=route, to_addr=parsed.from_addr, ctx=ctx, values=values,
                                           inbox_id=inbox_id, in_reply_to=parsed.rfc_message_id,
                                           suffix=suffix, now_ms=now)

    def send_receipt_for_result(self, item: PendingCommand, result: CommandResult, *, suffix: str = "") -> None:
        """``CommandResult`` → 回执(§2.8 末:``code`` → ``送达状态``、``ok`` → ``结果``、``source`` → ``确认方式``)。"""
        parsed_stub = ParsedMail(rfc_message_id=item.in_reply_to, from_addr=item.reply_to, to_addrs="",
                                 subject="", date_ms=None, body_text="")
        self._send_receipt(item.inbox_id, item.route, parsed_stub, item.parsed, code=result.code, ok=result.ok,
                           error=(result.error.message if result.error else None), source=result.source,
                           message_id=(result.data or {}).get("message_id"), cost_ms=result.cost_ms,
                           trace_id=result.trace_id, suffix=suffix)

    # ------------------------------------------------------------------ 进总线
    async def dispatch(self, bus: Any) -> list[CommandResult]:
        """把 ``ACCEPTED`` 的逐条投总线;拿到 ``CommandResult`` 后落 ``DONE`` 并发回执。

        D-2(§2.8 末):账号在登录阶段时 bus 立即回 ``LOGIN_REQUIRED``(``needs_human``),**不排队**;
        回执马上发出(``需人工：是``),``mail_inbox.status=DONE``。
        """
        out: list[CommandResult] = []
        items, self.pending = self.pending, []
        for item in items:
            result = await bus.submit(item.command)
            self._finish(item.inbox_id, DONE, f"done:{result.code}",
                         command_id=result.trace_id, trace_id=result.trace_id)
            if item.command.confirm is False:
                # §2.3.5:`确认=false` 或发起方不要回执 ⇒ RECEIPT_SKIPPED
                self._finish(item.inbox_id, RECEIPT_SKIPPED)
            else:
                self.send_receipt_for_result(item, result)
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
