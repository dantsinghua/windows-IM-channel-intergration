"""入站指令邮件 → ``Command`` → 总线 → 回执 —— 规格:docs/06 §2.2(三道闸)、§2.3(模板/签名/失败落库/高危确认)、§2.5(去重四层)、§2.8(字段映射)。

三道闸缺一不可(§2.2),顺序即本文件的执行顺序:
① **发件人白名单** ``allowed_senders``:不命中 → ``SENDER_DENIED``,**不回执**(否则等于给陌生人一个「这里有系统」的探针);
② **HMAC 验签**(指令钥 ``vault://mail/hmac/cmd/<短名>``):不符 → ``SIG_INVALID``,不回执;过期 ``EXPIRED``、重放 ``DUPLICATE_NONCE``;
③ **``allow_ops`` 白名单**(默认 = 所有 ``danger=false``):不在集合 → ``OP_DENIED`` + ``reason`` 前缀 ``NOT_ALLOWED:``,**回执**(发件人已验签,是真的)。

高危 op(目录 ``danger:true``)一律 ``202 待确认``(``CONFIRM_REQUIRED``),确认**不在邮件链路内闭环**(§2.3.6;v1 只有控制台一条通道)。
"""
from __future__ import annotations
from ..vault_client import VaultUnavailable
from .backends import MailTransientError
from typing import Any, Callable, Optional

from ..maintenance import DiskFullError
from .catalog import Catalog
from .codes import (
    ACCEPTED, CONFIRM_REQUIRED, DONE, MAIL_PARSE_FAILED, MAIL_SENDER_DENIED, OP_DENIED,
    PARSE_FAILED, REASON_NOT_ALLOWED, ROUTE_MISMATCH, SENDER_DENIED, TARGET_NOT_FOUND, UNSUPPORTED,
    DUPLICATE, INGEST_ERROR, MAIL_ALERT_CODES, OUT_OF_SCOPE, OVERSIZE, RECEIVED,
)
from .command_receipts import IDEM_KEY_MAX, PendingCommand, IngestResult, log, CommandReceipts
from .command_validation import CommandValidation, apply_image_attachment
from .config import MailConfig
from .fetcher import RawMail
from .mail_store import MailStore
from .parser import (
    ParsedMail, parse_command_body, parse_mime, subject_in_scope,
    title_line_regex,
)
from .routes import RouteTable
from .sign import args_digest
from .templates import scope_subject_prefixes


class MailIngest(CommandValidation, CommandReceipts):
    """一个 ``mailbox_key`` 一个实例;``ingest_raw`` 同步落库到终态或 ``ACCEPTED``,``dispatch`` 异步进总线。"""

    def __init__(self, mail_store: MailStore, routes: RouteTable, cfg: MailConfig, *, store: Any,
                 catalog: Catalog, sender: Any = None, clock: Optional[Callable[[], int]] = None,
                 alerts: Any = None, secret_of: Optional[Callable[[str], str]] = None):
        self.ms = mail_store
        self.routes = routes
        self.cfg = cfg
        self.store = store
        self.catalog = catalog
        self.sender = sender
        self.clock = clock or mail_store._now
        self.alerts = alerts
        self.secret_of = secret_of or (lambda ref: "")

    # ------------------------------------------------------------------ 工具
    def _alert(self, code: str, *, subject: str, evidence: Optional[dict[str, Any]] = None) -> None:
        if self.alerts is not None:
            self.alerts.firing(code, subject=subject, severity=MAIL_ALERT_CODES.get(code, "warn"),
                               evidence=evidence or {})

    def scope_prefixes(self) -> list[str]:
        """§2.6.4 范围圈定的主题前缀;§2.14.3 末:从生效模板的 ``subject_pattern`` 推导,不手填。

        默认 profile 下推导结果 = ``["QTRADE指令", "转发：微信消息", "QTRADE回执"]``。
        """
        return scope_subject_prefixes([self.cfg.template_out], [self.cfg.template_in.subject_pattern])

    def _finish(self, inbox_id: int, status: str, reason: str = "", **cols: Any) -> None:
        """落状态 + **追加** ``reason``(解析备注在前、状态原因在后)。

        §2.3.3 各条容错规则写的是 ``mail_inbox.reason += …``:``subject_mismatch``/``unknown_key:<键>``/
        ``duplicate_key``/``body_truncated`` 这些备注在受理路径上也必须留住(§2.3.1「以正文为准,并在
        ``mail_inbox.reason`` 记 ``subject_mismatch`` 供人看」),后续状态原因只能**追加**、不能覆盖。
        """
        row = self.ms.inbox_get(inbox_id) or {}
        merged = ";".join([p for p in ((row.get("reason") or "").strip(), reason.strip()) if p])
        self.ms.inbox_update(inbox_id, status=status, reason=merged or None, **cols)

    def _looks_like_our_template(self, body_text: str) -> bool:
        """§2.6.4 范围圈定的另一半:正文标题行是本系统两类模板之一。"""
        title_re = title_line_regex(self.cfg.template_in.title_line)
        info_title = self.cfg.template_out.info_title
        for ln in (body_text or "").splitlines():
            s = ln.strip()
            if title_re.match(ln) or (info_title and s == info_title) or s.startswith("QTrade 回执"):
                return True
        return False

    # ------------------------------------------------------------------ 入口
    def ingest_raw(self, mail: RawMail) -> str:
        """一封邮件的完整落库判定;返回 ``mail_inbox.status``。取信侧(fetcher)只管水位与 SIZE 门。"""
        try:
            return self._ingest_raw(mail).status
        except (DiskFullError, MailTransientError):
            # 02 §2.8.8:盘满不是「毒邮件」——隔离会再写一次库、且唯一键已见后盘满解除也不会重收。
            # 原样上抛:本轮取信记失败、水位不推进,下轮自然重收。
            raise
        except Exception as e:                                         # noqa: BLE001 —— §5「毒邮件」:隔离不放过
            log.exception("mail: 落库失败 %s", e)
            self._isolate(mail, e)
            return INGEST_ERROR

    def _ingest_raw(self, mail: RawMail) -> IngestResult:
        # ── §2.5 第 1 层:唯一键已见(崩溃窗口内同一封再拉到直接跳过)
        seen = (self.ms.inbox_by_uidl(mail.mailbox, mail.uidl) if mail.uidl
                else self.ms.inbox_by_uid(mail.mailbox, mail.folder, mail.uidvalidity, mail.uid or 0))
        if seen is not None and seen["status"] != RECEIVED:
            return IngestResult(status=str(seen["status"]), inbox_id=int(seen["id"]))
        parsed = parse_mime(mail.raw)
        now = self.clock()
        base: dict[str, Any] = {
            "mailbox": mail.mailbox, "protocol": mail.protocol, "folder": mail.folder,
            "uid": mail.uid, "uidvalidity": mail.uidvalidity, "uidl": mail.uidl,
            "rfc_message_id": parsed.message_id_or_hash(), "from_addr": parsed.from_addr,
            "to_addrs": parsed.to_addrs[:512], "subject": parsed.subject[:512], "date_ms": parsed.date_ms,
            "received_ms": now, "size_bytes": mail.size_bytes, "body_sha256": parsed.body_sha256,
        }
        if seen is not None:
            if any(seen[k] != base[k] for k in ("rfc_message_id", "from_addr", "subject", "body_sha256")):
                raise MailTransientError("Deferred message no longer matches its original UID")
            return self._classify(int(seen["id"]), mail, parsed, base)

        # ── §2.1 SIZE 门已在 fetcher 拦下:这里只登记元数据,**不存正文**;OVERSIZE ∈ NEVER_DELETE(R6-1)
        if mail.oversize:
            inbox_id = self.ms.inbox_insert(**base, status=OVERSIZE,
                                            reason=f"oversize:单封 {mail.size_bytes} 字节超过 max_message_bytes")
            return IngestResult(status=OVERSIZE, inbox_id=inbox_id)

        in_scope = (subject_in_scope(parsed.subject, self.scope_prefixes())
                    or self._looks_like_our_template(parsed.body_text))
        if not in_scope:
            # §2.6.4:范围外邮件只登记 uidl/subject/size,**正文不存、永不删**
            inbox_id = self.ms.inbox_insert(**base, status=OUT_OF_SCOPE, reason="out_of_scope:不是本系统的邮件")
            return IngestResult(status=OUT_OF_SCOPE, inbox_id=inbox_id)

        # ── §2.5 第 2 层:``rfc_message_id`` 唯一 —— **同一封信再被拉到**(UIDVALIDITY 变了的全量重扫、回落期重叠窗口),
        #     直接跳过、不插第二行(列上有 UNIQUE,本来也插不进去)
        same = self.ms.inbox_by_message_id(base["rfc_message_id"])
        if same is not None:
            return IngestResult(status=str(same["status"]), inbox_id=int(same["id"]))
        # ── §2.5 第 3 层:同内容、不同 ``Message-ID`` 的**重投**(邮件网关重发、发起方点了两次发送)落 DUPLICATE
        dup = self.ms.inbox_by_body_sha(parsed.body_sha256)
        if dup is not None:
            inbox_id = self.ms.inbox_insert(**base, status=DUPLICATE,
                                            reason="duplicate:同正文哈希的重投", first_inbox_id=int(dup["id"]))
            self._maybe_replay_receipt(inbox_id, dup, parsed)
            return IngestResult(status=DUPLICATE, inbox_id=inbox_id)

        inbox_id = self.ms.inbox_insert(**base, status=RECEIVED, body_text=parsed.body_text,
                                        attachments=[a.to_json() for a in parsed.attachments])
        return self._classify(inbox_id, mail, parsed, base)

    # ------------------------------------------------------------------ 三道闸 + 解析 + 路由
    def _classify(self, inbox_id: int, mail: RawMail, parsed: ParsedMail, base: dict[str, Any]) -> IngestResult:
        # 模板判别在白名单之前:不是本模板就只登记不处理(不需要知道发件人是谁)
        pc = parse_command_body(parsed.body_text, template=self.cfg.template_in,
                                subject=parsed.subject, body_truncated=parsed.body_truncated)
        if pc.status == UNSUPPORTED:
            self._finish(inbox_id, UNSUPPORTED, pc.reason_text, template="none")
            return IngestResult(status=UNSUPPORTED, inbox_id=inbox_id, reason=pc.reason_text)

        route = self.routes.route_for_inbox_account(mail.mailbox, pc.account_id, pc.channel)
        if route is None:
            self._finish(inbox_id, ROUTE_MISMATCH, "route_unresolved:收到本封的邮件账号没有可用路由")
            return IngestResult(status=ROUTE_MISMATCH, inbox_id=inbox_id)
        inb = route.inbound
        self.ms.inbox_update(inbox_id, route_id=route.id, effective_protocol=mail.protocol,
                             template="command", template_version=pc.template_version)

        # ── 闸 ①:发件人白名单(§2.2 第 1 闸)——不命中不处理、**不回执**
        allowed = {a.strip().lower() for a in inb.allowed_senders if a.strip()}
        if parsed.from_addr not in allowed:
            self._finish(inbox_id, SENDER_DENIED, "sender_denied:发件人不在 allowed_senders")
            self._alert(MAIL_SENDER_DENIED, subject=f"sender:{parsed.from_addr}",
                        evidence={"subject": parsed.subject[:200]})
            return IngestResult(status=SENDER_DENIED, inbox_id=inbox_id)

        if pc.status == PARSE_FAILED:
            self._finish(inbox_id, PARSE_FAILED, pc.reason_text)
            self._alert(MAIL_PARSE_FAILED, subject=f"inbox:{inbox_id}", evidence={"reason": pc.reason_text})
            if inb.reply_on_parse_failure:
                # §5「解析失败(模板对不上)」:白名单发件人的给回执 INVALID_ARGS(见 handoff「建议裁决 ④」)
                self._send_receipt(inbox_id, route, parsed, pc, code="INVALID_ARGS",
                                   error=f"指令邮件解析失败:{pc.reason_text}")
            return IngestResult(status=PARSE_FAILED, inbox_id=inbox_id, reason=pc.reason_text)

        short = inb.short_name_of(parsed.from_addr)
        # §2.3.1/§2.3.3:解析备注(``subject_mismatch``/``unknown_key:<键>``/``duplicate_key``/``body_truncated``)
        # **落库即写**——受理路径也要留住它们(`P-MAIL` 靠 `unknown_key` 看模板漂移的早期信号);
        # 之后每次落状态由 `_finish` 在其后**追加**原因,不覆盖。
        self.ms.inbox_update(inbox_id, req_id=pc.req_id, account_id=pc.account_id, op=pc.op,
                             reason=pc.reason_text or None)

        # ── 闸 ②:HMAC 验签(§2.3.4)。``nonce`` 列有 UNIQUE(from_addr, nonce):
        #     **查重通过之后**才写本行的 nonce,否则重放那一封自己就会撞唯一键(写在验签前 = 把 DUPLICATE_NONCE 变成落库异常)
        if inb.require_signature:
            try:
                err = self._verify_signature(inbox_id, route, parsed, pc, short)
            except VaultUnavailable:
                raise MailTransientError("Inbound signature key temporarily unavailable") from None
            if err is not None:
                return err
            self.ms.inbox_update(inbox_id, sig_ok=1, nonce=pc.nonce or None)

        def reject(status, stored_reason, code, error, *, reason=""):
            self._finish(inbox_id, status, stored_reason)
            self._send_receipt(inbox_id, route, parsed, pc, code=code, error=error)
            return IngestResult(status=status, inbox_id=inbox_id, reason=reason)

        # ── 路由归属(§2.15.1):`账号` 必须属于该路由覆盖的账号集合
        acct = self.store.get_account(pc.account_id)
        channel = acct["channel"] if acct else pc.channel
        if not route.covers(pc.account_id, channel):
            return reject(ROUTE_MISMATCH, "route_mismatch:该账号不属于收到本封的路由",
                          "TARGET_NOT_FOUND", "该账号不属于收到本封邮件的路由")
        if acct is None:
            return reject(TARGET_NOT_FOUND, "target_not_found:账号不存在", "TARGET_NOT_FOUND", f"账号不存在:{pc.account_id}")
        if pc.channel and pc.channel != acct["channel"]:
            return reject(DONE, "invalid_args:通道与账号实际通道不符", "INVALID_ARGS", "通道与账号实际通道不符")

        # ── op 与参数(§2.8:取值集合与参数名唯一来源 = 02 §3.10 能力目录)
        cap = self.catalog.get(pc.op)
        if cap is None:
            self._finish(inbox_id, PARSE_FAILED, "op_unknown:目录里没有这个 op")
            # §2.7:``MAIL_PARSE_FAILED`` 的触发 = 白名单发件人的指令邮件 `PARSE_FAILED`/`SIG_INVALID`/`EXPIRED`
            # ——`op_unknown`(§2.3.2)也是 `PARSE_FAILED`,同样要让 `P-MAIL` 看见(对方模板/目录对不上)
            self._alert(MAIL_PARSE_FAILED, subject=f"inbox:{inbox_id}", evidence={"reason": "op_unknown"})
            self._send_receipt(inbox_id, route, parsed, pc, code="INVALID_ARGS", error=f"未知操作:{pc.op}")
            return IngestResult(status=PARSE_FAILED, inbox_id=inbox_id, reason="op_unknown")

        # ── 闸 ③:allow_ops(默认 = 所有 danger=false;danger=true 须逐条显式配置)
        if pc.op not in self.catalog.expand_allow_ops(inb.allow_ops):
            reason = REASON_NOT_ALLOWED + f"op {pc.op} 不在 allow_ops"
            return reject(OP_DENIED, reason, "FORBIDDEN", "该操作未被允许经邮件触发", reason=reason)

        args, arg_err = self._coerce_args(cap, pc)
        if arg_err is not None:
            return reject(DONE, f"invalid_args:{arg_err.reason}", "INVALID_ARGS", arg_err.message, reason=arg_err.reason)
        apply_image_attachment(cap, args, parsed.attachments)

        # ── 幂等键改写(C-10):`mail:{发件人短名}:{req_id}`
        idem_key = f"mail:{short or 'unknown'}:{pc.req_id}"
        if len(idem_key) > IDEM_KEY_MAX:
            self._finish(inbox_id, PARSE_FAILED, "req_id:改写后超过 128 字符")
            return IngestResult(status=PARSE_FAILED, inbox_id=inbox_id)
        self.ms.inbox_update(inbox_id, idempotency_key=idem_key)

        dup_res = self._idempotency_check(inbox_id, route, parsed, pc, idem_key, args)
        if dup_res is not None:
            return dup_res

        # ── 高危:一律 202 待确认(§2.3.6),不进总线执行
        if cap.danger:
            now = self.clock()
            # `args_digest` 与 `confirm_expires_ms` **同一事务写**(R6-22/R6-7)
            self._finish(inbox_id, CONFIRM_REQUIRED, "confirm_required:高危操作已受理,待控制台确认",
                         args_digest=args_digest(args),
                         confirm_expires_ms=now + inb.danger_confirm_ttl_s * 1000)
            self._send_receipt(inbox_id, route, parsed, pc, code=CONFIRM_REQUIRED,
                               error="已受理,待确认,请到控制台 P-MAIL 待确认列表批准", ok=False)
            return IngestResult(status=CONFIRM_REQUIRED, inbox_id=inbox_id)

        cmd = self._build_command(pc, args, idem_key, parsed, cap)
        item = PendingCommand(inbox_id, cmd, route, pc, parsed.from_addr, parsed.rfc_message_id)
        if self.admit_command(item):
            return IngestResult(status=ACCEPTED, inbox_id=inbox_id)
        current = self.ms.inbox_get(inbox_id)
        return IngestResult(status=current["status"] if current else INGEST_ERROR, inbox_id=inbox_id)
