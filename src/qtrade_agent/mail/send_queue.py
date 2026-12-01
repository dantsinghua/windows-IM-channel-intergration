from __future__ import annotations
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional
from ..ids import ulid
from .codes import MAIL_ROUTE_UNRESOLVED
from .headers import join_addrs, recipients_of
from .mail_store import MailStore
from .routes import MailRoute
from .templates import RenderedMail, render_alert, render_message_mail, render_receipt

log = logging.getLogger("qtrade.mail.sender")

#: 02 #62 / 06 §2.5 末:这三个状态的行重投 = **复制新行**(原行留痕不动)
RESEND_COPY_STATES = frozenset({"DEAD", "DISCARDED", "SENT"})
RATE_HALVE_MS = 10 * 60 * 1000          # §2.1:服务商回 421/"too many"/"频率" 类响应 ⇒ 速率临时减半 10 分钟


@dataclass
class SendStats:
    sent: int = 0
    retried: int = 0
    dead: int = 0
    skipped_rate: int = 0
    errors: list[str] = field(default_factory=list)


def new_message_id() -> str:
    return f"<{ulid()}@qtrade.local>"


class SendQueue:

    # ------------------------------------------------------------------ 入队
    def _route_for(self, channel: Optional[str], account_id: Optional[str]) -> Optional[MailRoute]:
        route = self.routes.lookup(channel, account_id)
        if route is None or not route.outbound.enabled or not route.outbound_to:
            # §2.15.2:路由找不到 → 信息邮件不入队、记 MAIL_ROUTE_UNRESOLVED
            self._alert(MAIL_ROUTE_UNRESOLVED, subject=f"route:{channel or '*'}/{account_id or ''}")
            return None
        return route

    def _prepare_mail(self, *, kind: str, route: MailRoute, rendered: RenderedMail, dedup_key: str,
                      to: list[str], cc: list[str], in_reply_to: Optional[str] = None,
                      ref_inbox_id: Optional[int] = None, ref_message_id: Optional[str] = None,
                      ref_trace_id: Optional[str] = None, attachments: Optional[list[dict[str, Any]]] = None):
        return dict(
            kind=kind, route_id=route.id, to_addrs=join_addrs(to), cc_addrs=join_addrs(cc),
            subject=rendered.subject, body_text=rendered.body_text, body_html=rendered.body_html,
            attachments_json=json.dumps(attachments or [], ensure_ascii=False),
            rfc_message_id=new_message_id(), in_reply_to=in_reply_to,
            references_hdr=in_reply_to, ref_inbox_id=ref_inbox_id, ref_message_id=ref_message_id,
            ref_trace_id=ref_trace_id, template_version=self.cfg.template_version,
            template_profile=self.cfg.template_out.compat_profile, dedup_key=dedup_key)

    def _enqueue(self, *, now_ms: Optional[int] = None, **mail) -> Optional[int]:
        return self.ms.outbox_enqueue(**self._prepare_mail(**mail), now_ms=now_ms)

    def enqueue_message(self, ctx: dict[str, Any], *, channel: str, account_id: str,
                        session_id: Optional[str] = None, ref_message_id: Optional[str] = None,
                        dedup_suffix: str = "", attachments: Optional[list[dict[str, Any]]] = None,
                        now_ms: Optional[int] = None) -> Optional[int]:
        """§2.4.1 信息邮件:**一消息一邮件**;发给谁/用哪个 SMTP/用哪套模板都按 ``mail_routes``(§2.15.1)。"""
        if channel not in self.cfg.outbound.enabled_channels:
            return None
        route = self._route_for(channel, account_id)
        if route is None:
            return None
        rendered = render_message_mail(self.cfg.template_out, ctx)
        to, cc = recipients_of(route, session_id=session_id)             # 🔴 收件人只来自路由(§2.4.1a 规则 2)
        key = f"message:{ref_message_id or ctx.get('message_id')}{(':' + dedup_suffix) if dedup_suffix else ''}"
        oid = self._enqueue(kind="message", route=route, rendered=rendered, dedup_key=key, to=to, cc=cc,
                            ref_message_id=ref_message_id, attachments=attachments, now_ms=now_ms)
        if oid is not None and rendered.render_notes and _has_render_notes(self.ms):
            self.ms.outbox_update(oid, render_notes=rendered.render_notes)
        return oid

    def enqueue_receipt(self, *, route: MailRoute, to_addr: str, ctx: dict[str, Any], values: dict[str, str],
                        inbox_id: int, in_reply_to: Optional[str], suffix: str = "",
                        now_ms: Optional[int] = None) -> Optional[int]:
        """§2.4.2 回执:用**收到指令的那条路由**的 outbound 发(``In-Reply-To`` 才能叠在一起,§2.15.1)。

        ``receipt_to_sender=true`` 时收件人 = 指令邮件的 ``From``(它已过白名单+验签,是配置认可的地址)。
        """
        return self.ms.outbox_enqueue(**self.prepare_receipt(route=route, to_addr=to_addr, ctx=ctx, values=values,
                                                           inbox_id=inbox_id, in_reply_to=in_reply_to, suffix=suffix),
                                      now_ms=now_ms)

    def prepare_receipt(self, *, route, to_addr, ctx, values, inbox_id, in_reply_to, suffix=""):
        rendered = render_receipt(self.cfg.template_out, ctx, values)
        to = [to_addr] if (self.cfg.outbound.receipt_to_sender and to_addr) else list(route.outbound_to)
        key = f"receipt:{inbox_id}{suffix}"
        return self._prepare_mail(kind="receipt", route=route, rendered=rendered, dedup_key=key, to=to, cc=[],
                                  in_reply_to=in_reply_to, ref_inbox_id=inbox_id)

    def enqueue_alert(self, *, ctx: dict[str, Any], lines: list[tuple[str, str]], dedup_key: str,
                      now_ms: Optional[int] = None) -> Optional[int]:
        """§2.16.2:``kind='alert'``;收件人 ``alert_to`` **恒取 default 路由的 ``outbound_json``**,占位符永不影响收件人。"""
        route = self.routes.lookup(None, None)
        if route is None or not route.outbound.enabled:
            self._alert(MAIL_ROUTE_UNRESOLVED, subject="route:*/")
            return None
        rendered = render_alert(self.cfg.template_out, ctx, lines)
        to = list(route.outbound.alert_to or route.outbound_to)
        return self._enqueue(kind="alert", route=route, rendered=rendered, dedup_key=dedup_key, to=to, cc=[],
                             now_ms=now_ms)

    # ------------------------------------------------------------------ P-MAIL 动作(§3.2)
    def resend(self, outbox_id: int, *, now_ms: Optional[int] = None) -> Optional[int]:
        """``POST /mail/outbox/{id}/resend``(02 #62)/ `P-MAIL`【重发回执】(§2.5 末)。

        **已经走完投递的行(``DEAD``/``DISCARDED``/``SENT``)一律「复制一行重新入队」**,``dedup_key`` 加后缀
        ``#2``、多次重发依次递增(``#3``…),**原行一个字不动** —— 原来那封的投递留痕(``sent_ms``/``smtp_response``)
        是追溯的一环,就地改回 ``QUEUED`` 会把它覆盖掉。
        还在队列里的(``QUEUED``/``RETRY``/``SENDING``)本来就没发出去,就地清零重来,不产生第二封。
        """
        row = self.ms.outbox_get(outbox_id)
        if row is None:
            return None
        now = now_ms or self.clock()
        if row["status"] not in RESEND_COPY_STATES:
            self.ms.outbox_update(outbox_id, status="QUEUED", attempts=0, next_attempt_ms=0, last_error=None)
            return outbox_id
        base = re.sub(r"#\d+$", "", row["dedup_key"])
        for n in range(2, 1000):                        # `dedup_key` 唯一:撞上就往后挪一位(#2 → #3 → …)
            new_id = self._copy_row(row, f"{base}#{n}", now)
            if new_id is not None:
                return new_id
        return None

    def _copy_row(self, row: dict[str, Any], dedup_key: str, now: int) -> Optional[int]:
        return self.ms.outbox_enqueue(
            kind=row["kind"], route_id=row.get("route_id"), to_addrs=row["to_addrs"], cc_addrs=row["cc_addrs"],
            subject=row["subject"], body_text=row["body_text"], body_html=row.get("body_html"),
            attachments_json=row.get("attachments_json"), rfc_message_id=new_message_id(),
            in_reply_to=row.get("in_reply_to"), references_hdr=row.get("references_hdr"),
            ref_inbox_id=row.get("ref_inbox_id"), ref_message_id=row.get("ref_message_id"),
            ref_trace_id=row.get("ref_trace_id"), template_id=row.get("template_id"),
            template_version=row["template_version"], template_profile=row.get("template_profile", "qtrade-v1"),
            dedup_key=dedup_key, now_ms=now)

    def discard(self, outbox_id: int) -> None:
        """``POST /mail/outbox/{id}/discard``。"""
        self.ms.outbox_update(outbox_id, status="DISCARDED")


@dataclass
class _RouteShim:
    """给 ``build_headers`` 的最小面:收件人取**入队时固化**的那一份(§2.15.3:在途行不受路由改动影响)。"""
    route: MailRoute
    to: list[str]
    cc: list[str]

    @property
    def outbound_from(self) -> str:
        return self.route.outbound_from

    @property
    def outbound_to(self) -> list[str]:
        return self.to

    @property
    def outbound_cc(self) -> list[str]:
        return self.cc


def _has_render_notes(ms: MailStore) -> bool:
    """``mail_outbox.render_notes`` 是 06 §3.1 提的列,02 v1 DDL 尚未建(见 handoff「建议裁决 ⑤」)。"""
    cols = {r[1] for r in ms.con.execute("PRAGMA table_info(mail_outbox)").fetchall()}
    return "render_notes" in cols
