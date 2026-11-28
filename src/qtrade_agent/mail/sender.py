"""出站:模板渲染 → ``mail_outbox`` 入队 → SMTP 投递 —— 规格:docs/06 §2.1(SMTP 发送/重试/限速)、§2.4(信息邮件与回执)、§2.16.2(告警邮件)。

硬口径:
- ``Message-ID`` 由本系统生成 ``<{ulid}@qtrade.local>``;回执设 ``In-Reply-To``/``References`` = 指令邮件的 ``Message-ID``(§2.1)。
- 重试 ``backoff = [30s,1m,2m,5m,10m,20m,30m,60m]``、``max_attempts = 8`` 超过置 ``DEAD`` 并发 ``MAIL_OUTBOX_DEAD``;
  **5xx 永久码(550/552/553)不重试直接 DEAD**;535 认证失败按「环境故障」退避且触发 ``MAIL_AUTH_FAILED``。
- 限速令牌桶 ``send_rate_per_min = 20``、``send_burst = 5``;服务商回「too many」类响应时速率临时减半 10 分钟。
- 队列消费单线程、按 ``next_attempt_ms`` 排序;**一封发送失败不阻塞后面**。
- 🔴 设头只走 ``headers.build_headers()``(基线 §11.17 ⑥ [HDRSAN]),**收件人恒来自路由**,占位符永不影响收件人。
"""
from __future__ import annotations
import json
from typing import Any, Callable, Optional

from .backends import MailAuthError, SmtpPermanentError, SmtpTemporaryError
from .codes import (
    MAIL_ALERT_CODES, MAIL_AUTH_FAILED, MAIL_OUTBOX_DEAD, MAIL_SMTP_FAILING, RECEIPT_SENT,
)
from .config import MailConfig
from .headers import build_headers
from .mail_store import MailStore
from .routes import MailRoute, RouteTable
from .send_queue import (
    _RouteShim, RATE_HALVE_MS, SendStats, SendQueue, log, RESEND_COPY_STATES, new_message_id,
    _has_render_notes,
)


class MailSender(SendQueue):
    """出站队列(每个 SMTP 账户一条消费线程;本类只做一轮 ``run_once()``,调度由 scheduler 给,见 handoff)。"""

    def __init__(self, mail_store: MailStore, routes: RouteTable, cfg: MailConfig, *,
                 smtp_factory: Optional[Callable[[MailRoute], Any]] = None,
                 clock: Optional[Callable[[], int]] = None, alerts: Any = None):
        self.ms = mail_store
        self.routes = routes
        self.cfg = cfg
        self.smtp_factory = smtp_factory
        self.clock = clock or mail_store._now
        self.alerts = alerts
        self._tokens: float = float(cfg.outbound.send_burst)
        self._tokens_ms: int = 0
        self._halved_until_ms: int = 0
        self._consecutive_failures = 0

    def _alert(self, code: str, *, subject: str, evidence: Optional[dict[str, Any]] = None,
               severity: Optional[str] = None) -> None:
        if self.alerts is not None:
            self.alerts.firing(code, subject=subject, severity=severity or MAIL_ALERT_CODES.get(code, "warn"),
                               evidence=evidence or {})

    def run_once(self, *, now_ms: Optional[int] = None, limit: int = 50) -> SendStats:
        """消费一轮队列。一封失败只影响它自己(``attempts``/``next_attempt_ms``),后面的照发。"""
        stats = SendStats()
        now = now_ms or self.clock()
        if not (self.cfg.enabled and self.cfg.outbound.enabled):
            return stats
        by_route: dict[Optional[int], MailRoute] = {r.id: r for r in self.routes.routes}
        backend_cache: dict[Optional[int], Any] = {}
        try:
            for row in self.ms.outbox_due(now_ms=now, limit=limit):
                obligation, attachments = self._delivery_prepare(row, now)
                if attachments is False:
                    continue
                if not self._take_token(now):
                    stats.skipped_rate += 1
                    continue
                route = by_route.get(row.get("route_id"))
                if obligation is not None:
                    current_route = self.ms.con.execute('SELECT * FROM mail_routes WHERE id=?', (row['route_id'],)).fetchone()
                    route = MailRoute.from_row(dict(current_route)) if current_route else None
                else:
                    route = route or self.routes.lookup(None, None)
                if route is None:
                    self._fail_permanent(row, "路由不存在", now)
                    stats.dead += 1
                    continue
                backend = backend_cache.get(route.id)
                if backend is None:
                    if self.smtp_factory is None:
                        return stats
                    backend = self.smtp_factory(route)
                    try:
                        backend.connect_login()
                    except MailAuthError as e:
                        self._alert(MAIL_AUTH_FAILED, subject=f"smtp:{route.outbound.host}",
                                    evidence={"last_error": str(e)})
                        self._retry(row, str(e), now, host=route.outbound.host)
                        stats.retried += 1
                        continue
                    except SmtpTemporaryError as e:
                        self._retry(row, str(e), now, host=route.outbound.host)
                        stats.retried += 1
                        continue
                    backend_cache[route.id] = backend
                wire = self.build_mime(row, route, prepared_attachments=attachments) if attachments is not None else self.build_mime(row, route)
                if not self._claim(row, obligation, self.clock()):
                    continue
                try:
                    resp = backend.send(route.outbound_from,
                                        [a.strip() for a in (row.get("to_addrs") or "").split(",") if a.strip()]
                                        + [a.strip() for a in (row.get("cc_addrs") or "").split(",") if a.strip()],
                                        wire)
                except SmtpPermanentError as e:
                    self._fail_permanent(row, str(e), now)               # 5xx:重试只会重复挨拒
                    stats.dead += 1
                    continue
                except (SmtpTemporaryError, MailAuthError) as e:
                    self._retry(row, str(e), now, host=route.outbound.host)
                    stats.retried += 1
                    stats.errors.append(str(e))
                    continue
                self._succeed(row, resp, now, host=route.outbound.host)
                stats.sent += 1
        finally:
            for b in backend_cache.values():
                try:
                    b.quit()
                except Exception:                                        # noqa: BLE001
                    pass
        return stats

    def _succeed(self, row: dict[str, Any], resp: str, now: int, *, host: str = "") -> None:
        self.ms.outbox_update(row["id"], status="SENT", sent_ms=now, smtp_response=resp, last_error=None)
        from .delivery import expire_once
        expire_once(self.ms._store, self.cfg, self.clock(), 50)
        self._consecutive_failures = 0
        if self.alerts is not None:
            self.alerts.resolve(MAIL_SMTP_FAILING, subject=f"smtp:{host}")
        if row.get("kind") == "receipt" and row.get("ref_inbox_id"):
            # §2.3.5 状态流转:DONE → RECEIPT_SENT(回执真的发出去了才改)
            self.ms.inbox_update(int(row["ref_inbox_id"]), status=RECEIPT_SENT)

    def _retry(self, row: dict[str, Any], err: str, now: int, *, host: str = "") -> None:
        attempts = int(row.get("attempts") or 0) + 1
        self._consecutive_failures += 1
        if "too many" in err.lower() or "频率" in err or err.startswith("421"):
            self._halved_until_ms = now + RATE_HALVE_MS
        if attempts > self.cfg.outbound.max_attempts:
            self._fail_permanent(row, err, now, attempts=attempts)
            return
        self.ms.outbox_update(row["id"], status="RETRY", attempts=attempts, last_error=err,
                              next_attempt_ms=now + self._backoff_ms(attempts))
        if self._consecutive_failures >= 3:
            # §2.7 告警表:`MAIL_SMTP_FAILING` 的 subject = **`smtp:<host>`**——
            # 多路由/多 SMTP 时各算各的去重键,`P-MAIL` 才认得出是哪台 SMTP 在失败
            self._alert(MAIL_SMTP_FAILING, subject=f"smtp:{host}",
                        evidence={"last_error": err, "consecutive": self._consecutive_failures, "host": host})

    def _fail_permanent(self, row: dict[str, Any], err: str, now: int, *, attempts: Optional[int] = None) -> None:
        self.ms.outbox_update(row["id"], status="DEAD", last_error=err,
                              attempts=attempts if attempts is not None else int(row.get("attempts") or 0) + 1)
        self._alert(MAIL_OUTBOX_DEAD, subject=f"outbox:{row['id']}", evidence={"last_error": err})

    # ------------------------------------------------------------------ 投递
    def _take_token(self, now_ms: int) -> bool:
        """令牌桶 ``send_rate_per_min``/``send_burst``;减半期内速率折半(§2.1)。"""
        rate = self.cfg.outbound.send_rate_per_min
        if now_ms < self._halved_until_ms:
            rate = max(1, rate // 2)
        if self._tokens_ms == 0:
            self._tokens_ms = now_ms
        elapsed = max(0, now_ms - self._tokens_ms)
        self._tokens = min(float(self.cfg.outbound.send_burst), self._tokens + elapsed * rate / 60000.0)
        self._tokens_ms = now_ms
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True

    def _backoff_ms(self, attempts: int) -> int:
        table = self.cfg.outbound.backoff_s
        return int(table[min(max(attempts - 1, 0), len(table) - 1)]) * 1000

    def build_mime(self, row: dict[str, Any], route: MailRoute, *, prepared_attachments=None) -> bytes:
        """🔴 唯一设头入口:``build_headers()``(禁止手拼 ``msg['Subject']=``,§2.4.1a 模块级强制)。"""
        extra = {"Message-ID": row.get("rfc_message_id")}
        if row.get("in_reply_to"):
            extra["In-Reply-To"] = row["in_reply_to"]
        if row.get("references_hdr"):
            extra["References"] = row["references_hdr"]
        shim = _RouteShim(route, to=[a for a in (row.get("to_addrs") or "").split(",") if a.strip()],
                          cc=[a for a in (row.get("cc_addrs") or "").split(",") if a.strip()])
        msg = build_headers(shim, row.get("subject") or "", extra=extra)
        msg.set_content(row.get("body_text") or "")
        if row.get("body_html"):
            msg.add_alternative(row["body_html"], subtype="html")       # multipart/alternative 两份正文
        for att in (prepared_attachments if prepared_attachments is not None else json.loads(row.get("attachments_json") or "[]")):
            if prepared_attachments is not None:
                main, _, sub = att['mime'].partition('/')
                msg.add_attachment(att['data'], maintype=main, subtype=sub or 'octet-stream', filename=att['name'])
                continue
            path = att.get("path")
            if not path:
                continue
            try:
                with open(path, "rb") as f:
                    data = f.read(int(self.cfg.outbound.max_attachment_mb * 1024 * 1024) + 1)
            except OSError:
                continue                                                # 附件取不到不阻塞正文(§2.4.1「仍超或非图片 → 不附」同理)
            if len(data) > self.cfg.outbound.max_attachment_mb * 1024 * 1024:
                continue
            msg.add_attachment(data, maintype="application", subtype="octet-stream",
                               filename=str(att.get("name") or "attachment"))
        return msg.as_bytes()

    def _delivery_prepare(self, row, now):
        from .delivery import AttachmentError, current_obligation, prepare_attachments, shorten_expiry_in_tx, transition, validate_obligation
        store = self.ms._store
        r = self.ms.con.execute('SELECT * FROM mail_delivery_obligation WHERE outbox_id=?', (row['id'],)).fetchone()
        if r is None:
            if row['dedup_key'].startswith('delivery:'):
                # Manual copies retain the frozen attachment facts, but own a new outbox/RFC ID.
                try:
                    return None, prepare_attachments(store, json.loads(row['attachments_json'] or '[]'), self.cfg)
                except AttachmentError as e:
                    if e.state == 'WAIT_MEDIA':
                        self._retry(row, e.reason, now)
                    else:
                        self._fail_permanent(row, e.reason, now)
                    return None, False
            return None, None
        ob = dict(r)
        failure = validate_obligation(store, self.ms.con, ob, self.cfg, now)
        attachments = None
        if failure is None:
            try:
                attachments = prepare_attachments(store, json.loads(ob['media_json']), self.cfg)
            except AttachmentError as e:
                failure = e.state, e.reason
        if failure:
            with store._tx() as c:
                current = current_obligation(c, ob)
                if current is not None:
                    ob = current
                    shorten_expiry_in_tx(store, c, ob, now)
                    transition(c, ob, *failure, now, self.cfg)
            return ob, False
        return ob, attachments

    def _claim(self, row, obligation, now):
        from .delivery import current_obligation, shorten_expiry_in_tx, transition, validate_obligation
        with self.ms._store._tx() as c:
            if obligation is not None:
                current = current_obligation(c, obligation, ('MATERIALIZED',))
                if current is None:
                    return False
                shorten_expiry_in_tx(self.ms._store, c, current, now)
                failure = validate_obligation(self.ms._store, c, current, self.cfg, now)
                if failure:
                    transition(c, current, *failure, now, self.cfg)
                    return False
            return c.execute("UPDATE mail_outbox SET status='SENDING' WHERE id=? AND status IN ('QUEUED','RETRY')", (row['id'],)).rowcount == 1
