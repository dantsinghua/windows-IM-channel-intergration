from __future__ import annotations
import json
from datetime import datetime
from typing import Any, Optional
from ..bus.validate import canonical_args_hash as _args_hash
from ..models import Command, CommandError, CommandOrigin
from .codes import (
    CONFIRM_REQUIRED, DUPLICATE, DUPLICATE_NONCE, EXPIRED, MAIL_PARSE_FAILED, PARSE_FAILED, SIG_INVALID,
)
from .parser import Attachment, ParsedCommand, ParsedMail, parse_command_body, pick_image_attachment
from .routes import MailRoute
from .sign import command_canonical, verify
from .command_receipts import IngestResult


def stored_command_args(row, template, catalog, ingest, parse):
    command = parse(row.get("body_text") or "", template=template, subject=row.get("subject") or "")
    if not command.ok:
        return None
    capability = catalog.get(command.op)
    if capability is None:
        return None
    args, error = ingest._coerce_args(capability, command)
    if error is None:
        apply_image_attachment(capability, args, stored_mail(row).attachments)
    return (command, capability, args) if error is None else None


def stored_mail(row):
    attachments = [Attachment(a["name"], b"", a["mime_sniffed"], a["sha256"])
                   for a in json.loads(row.get("attach_json") or "[]")]
    message_id = row.get("rfc_message_id")
    if message_id == "sha256-" + (row.get("body_sha256") or ""):
        message_id = None
    return ParsedMail(rfc_message_id=message_id, from_addr=row.get("from_addr") or "",
                      to_addrs=row.get("to_addrs") or "", subject=row.get("subject") or "",
                      date_ms=row.get("date_ms"), body_text=row.get("body_text") or "", attachments=attachments)


def apply_image_attachment(cap, args, attachments):
    if cap.op.startswith("send_") and attachments:
        wanted = args.get("image")
        att = pick_image_attachment(attachments, wanted if isinstance(wanted, str) else None)
        if att is not None:
            args["image"] = {"media_ref": att.name, "sha256": att.sha256}   # §2.8:总线只传引用


class CommandValidation:

    # ------------------------------------------------------------------ 验签
    def _signature_denied(self, inbox_id: int, reason: str) -> IngestResult:
        self._finish(inbox_id, SIG_INVALID, "sig_invalid:" + reason, sig_ok=0)
        self._alert(MAIL_PARSE_FAILED, subject=f"inbox:{inbox_id}", evidence={"reason": "sig_invalid"})
        return IngestResult(status=SIG_INVALID, inbox_id=inbox_id)

    def _verify_signature(self, inbox_id: int, route: MailRoute, parsed: ParsedMail, pc: ParsedCommand,
                          short: Optional[str]) -> Optional[IngestResult]:
        inb = route.inbound
        if not (pc.signature and pc.timestamp and pc.nonce):
            return self._signature_denied(inbox_id, "缺少签名/时间戳/随机数")
        key = inb.hmac.get(short or "")
        if key is None or not key.secret_ref:
            return self._signature_denied(inbox_id, "该发件人没有登记指令密钥")
        # 时间容差(§2.3.4):邮件是异步的,默认 600 s
        try:
            ts = datetime.fromisoformat(pc.timestamp.replace("Z", "+00:00"))
            drift = abs(self.clock() / 1000 - ts.timestamp())
        except ValueError:
            self._finish(inbox_id, PARSE_FAILED, "timestamp:不是合法 ISO 8601")
            return IngestResult(status=PARSE_FAILED, inbox_id=inbox_id)
        if drift > inb.sig_time_tolerance_s:
            self._finish(inbox_id, EXPIRED, f"expired:时间戳与 Agent 时钟差 {int(drift)} s")
            self._alert(MAIL_PARSE_FAILED, subject=f"inbox:{inbox_id}", evidence={"reason": "expired"})
            return IngestResult(status=EXPIRED, inbox_id=inbox_id)
        # 防重放:(from_addr, nonce) 唯一(同 nonce 不同 req_id 是重放攻击)
        seen = self.ms.inbox_nonce_seen(parsed.from_addr, pc.nonce)
        if seen is not None and int(seen["id"]) != inbox_id:
            self._finish(inbox_id, DUPLICATE_NONCE, "duplicate_nonce:随机数 24h 内重复")
            return IngestResult(status=DUPLICATE_NONCE, inbox_id=inbox_id)
        # ``args`` 用**解析出的原始对象**(展开形式值一律字符串),与发起方(附录 A)算的那份逐字相同;
        # 类型转型发生在验签之后的 ``_coerce_args``,不影响签名。
        canonical = command_canonical(
            req_id=pc.req_id, account_id=pc.account_id, op=pc.op, session=pc.session, args=pc.args,
            timestamp=pc.timestamp, nonce=pc.nonce,
            attachments=[{"name": a.name, "bytes": a.data} for a in parsed.attachments])
        if not verify(canonical, self.secret_of(key.secret_ref), pc.signature):
            return self._signature_denied(inbox_id, "签名不符")
        return None

    # ------------------------------------------------------------------ 参数校验(同一份 args_schema,与 HTTP 入口同一条路)
    def _coerce_args(self, cap: Any, pc: ParsedCommand) -> tuple[dict[str, Any], Optional[CommandError]]:
        props = cap.properties
        args: dict[str, Any] = {}
        for k, v in pc.args.items():
            if k not in props:
                if not cap.additional_properties:
                    return {}, CommandError(f"未知参数 {k}", reason="unknown_property", details=[{"pointer": f"/{k}"}])
                args[k] = v
                continue
            want = str((props[k] or {}).get("type") or "string")
            if isinstance(v, str) and want in ("integer", "number", "boolean"):
                try:
                    args[k] = (int(v) if want == "integer" else float(v) if want == "number"
                               else v.strip().lower() in ("true", "1", "是"))
                except ValueError:
                    return {}, CommandError(f"参数 {k} 类型不符", reason="type_mismatch", details=[{"pointer": f"/{k}"}])
            else:
                args[k] = v
        for req in cap.required:
            if req not in args:
                return {}, CommandError(f"缺少必填参数 {req}", reason="missing_property", details=[{"pointer": f"/{req}"}])
        return args, None

    def _build_command(self, pc: ParsedCommand, args: dict[str, Any], idem_key: str,
                       parsed: ParsedMail, cap: Any) -> Command:
        """§2.8 邮件字段 ↔ ``Command`` 字段的搬运(本表只定搬运,不定义任何 op 的语义)。"""
        inb_max = self.cfg.inbound.max_timeout_ms
        timeout = pc.timeout_ms if pc.timeout_ms is not None else 30000
        return Command(
            account_id=pc.account_id, op=pc.op, args=args, idempotency_key=idem_key,
            confirm=(pc.confirm if (pc.confirm is not None and cap.confirmable) else True),
            timeout_ms=min(timeout, inb_max),
            origin=CommandOrigin(transport="email", actor="mail:" + parsed.from_addr, ip=None),
            submitted_at_ms=self.clock())

    # ------------------------------------------------------------------ 幂等(§2.5 第 4 层)
    def _idempotency_check(self, inbox_id: int, route: MailRoute, parsed: ParsedMail, pc: ParsedCommand,
                           idem_key: str, args: dict[str, Any]) -> Optional[IngestResult]:
        # 未确认前重投仍停在同一条待确认记录(不重复开待确认,§2.3.6「幂等」行)
        row = self.ms.inbox_by_req(req_id=pc.req_id, from_addr=parsed.from_addr, exclude_id=inbox_id,
                                   status=CONFIRM_REQUIRED)
        if row is not None:
            self.ms.inbox_update(inbox_id, status=DUPLICATE, first_inbox_id=int(row["id"]),
                                 reason="duplicate:同 req_id 仍在待确认")
            return IngestResult(status=DUPLICATE, inbox_id=inbox_id)

        first = self.ms.inbox_by_req(req_id=pc.req_id, from_addr=parsed.from_addr, exclude_id=inbox_id)
        prev = self.store.idem_get(pc.account_id, idem_key)
        if first is None and prev is None:
            return None
        args_hash = _args_hash(args)
        # 「同参数」的判据 = 把**首封已验签的 body_text 重解析**出来的 args 再算一次(与 approve 同一条路,R6-22);
        # 首封行不在了(已被行清理)就退到 `idempotency.args_hash`。
        prev_hash = self._args_hash_of_row(first) if first is not None else (prev or {}).get("args_hash")
        if prev_hash is not None and prev_hash != args_hash:
            # §2.5「边界」:同 req_id 不同参数 ⇒ **两者都不执行**,回执 INVALID_ARGS
            self._finish(inbox_id, DUPLICATE, "req_id_reused_with_different_body",
                                 first_inbox_id=int(first["id"]) if first else None)
            self._send_receipt(inbox_id, route, parsed, pc, code="INVALID_ARGS",
                               error="指令ID 已被使用且内容不同,请换新 ID")
            return IngestResult(status=DUPLICATE, inbox_id=inbox_id, reason="req_id_reused_with_different_body")
        self._finish(inbox_id, DUPLICATE, "duplicate:同 req_id 同参数的重投",
                             first_inbox_id=int(first["id"]) if first else None)
        # **回执照发**(发起方重投多半是没收到回执),内容取首封的 CommandResult
        trace = (prev or {}).get("trace_id") or (first or {}).get("trace_id")
        result = self.store.get_command_result(trace) if trace else None
        self._send_receipt(inbox_id, route, parsed, pc, code="IDEMPOTENT_REPLAY",
                           message_id=((result or {}).get("data") or {}).get("message_id"), trace_id=trace)
        return IngestResult(status=DUPLICATE, inbox_id=inbox_id)

    def _args_hash_of_row(self, row: dict[str, Any]) -> Optional[str]:
        """重解析首封的 ``body_text`` 得到它当初的 args(参数来源只有这一处,不另存一份快照)。"""
        rebuilt = stored_command_args(row, self.cfg.template_in, self.catalog, self, parse_command_body)
        return _args_hash(rebuilt[2]) if rebuilt is not None else None
