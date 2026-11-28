from __future__ import annotations

from ..store.transactions import write_count
from ..store.rows import first_row, all_rows as _rows, insert_record
import sqlite3
from typing import Any, Optional


class OutboxRows:

    # ================================================================ mail_outbox
    def outbox_enqueue(self, *, kind: str, to_addrs: str, subject: str, body_text: str,
                       rfc_message_id: str, dedup_key: str, template_version: str,
                       cc_addrs: str = "", body_html: Optional[str] = None,
                       attachments_json: Optional[str] = None, in_reply_to: Optional[str] = None,
                       references_hdr: Optional[str] = None, ref_inbox_id: Optional[int] = None,
                       ref_message_id: Optional[str] = None, ref_trace_id: Optional[str] = None,
                       route_id: Optional[int] = None, template_id: Optional[int] = None,
                       template_profile: str = "qtrade-v1", now_ms: Optional[int] = None) -> Optional[int]:
        """入队一封出站邮件;``dedup_key`` 撞唯一键返回 ``None``(§3.1:防同一条消息/回执重复入队)。"""
        now = now_ms or self._now()
        with self._store._tx() as c:
            try:
                values = dict(
                    kind=kind, route_id=route_id, to_addrs=to_addrs, cc_addrs=cc_addrs, subject=subject,
                    body_text=body_text, body_html=body_html, attachments_json=attachments_json or "[]",
                    rfc_message_id=rfc_message_id, in_reply_to=in_reply_to, references_hdr=references_hdr,
                    ref_inbox_id=ref_inbox_id, ref_message_id=ref_message_id, ref_trace_id=ref_trace_id,
                    template_id=template_id, template_version=template_version, template_profile=template_profile,
                    dedup_key=dedup_key,
                )
                cur = self._insert_queued(c, values, now)
                return int(cur.lastrowid)
            except sqlite3.IntegrityError as error:
                if getattr(error, 'sqlite_errorname', '') != 'SQLITE_CONSTRAINT_UNIQUE':
                    raise
                existing = c.execute('SELECT * FROM mail_outbox WHERE dedup_key=?', (dedup_key,)).fetchone()
                identity = ("kind", "route_id", "to_addrs", "cc_addrs", "ref_message_id", "ref_inbox_id", "ref_trace_id")
                if existing is None or any(existing[key] != values[key] for key in identity):
                    raise
                return None

    @staticmethod
    def _insert_queued(c, values, now):
        return insert_record(c, "mail_outbox", dict(values, status="QUEUED", attempts=0,
                                                    next_attempt_ms=0, created_ms=now))

    @staticmethod
    def outbox_enqueue_in_tx(c, *, prepared_mail, now_ms):
        values = dict(prepared_mail)
        existing = c.execute('SELECT * FROM mail_outbox WHERE dedup_key=?', (values['dedup_key'],)).fetchone()
        if existing is not None:
            if any(existing[k] != v for k, v in prepared_mail.items()):
                raise ValueError('mail_outbox_dedup_identity_conflict')
            return int(existing['id'])
        cur = OutboxRows._insert_queued(c, values, now_ms)
        return int(cur.lastrowid)

    def outbox_get(self, outbox_id: int) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT * FROM mail_outbox WHERE id=?", (outbox_id,)))

    def recover_interrupted_sends(self) -> int:
        return write_count(self._store, "UPDATE mail_outbox SET status='DEAD', last_error='smtp_outcome_unknown' WHERE status='SENDING'")

    def outbox_due(self, *, now_ms: int, limit: int = 50) -> list[dict[str, Any]]:
        """§2.1:队列消费单线程、按 ``next_attempt_ms`` 排序;一封失败不阻塞后面。"""
        return _rows(self.con.execute(
            "SELECT * FROM mail_outbox WHERE status IN ('QUEUED','RETRY') AND next_attempt_ms <= ?"
            " ORDER BY next_attempt_ms, id LIMIT ?", (now_ms, limit)))

    def outbox_update(self, outbox_id: int, **cols: Any) -> None:
        self._update_row("mail_outbox", outbox_id, cols)

    def outbox_has_pending_receipt(self, inbox_id: int) -> bool:
        """§2.6.1 末:``DONE`` 但回执还在 ``mail_outbox`` 队列里(``QUEUED``/``RETRY``)的不删。"""
        r = self.con.execute(
            "SELECT 1 FROM mail_outbox WHERE ref_inbox_id=? AND kind='receipt' AND status IN ('QUEUED','RETRY') LIMIT 1",
            (inbox_id,)).fetchone()
        return r is not None

    def outbox_counts(self, route_id: Optional[int] = None) -> dict[str, int]:
        """§2.7 ``GET /mail/status`` 的 ``outbound`` 段:``queued/retrying/dead``;给 ``route_id`` 只数该路由的行(#56 按路由)。"""
        if route_id is None:
            cur = self.con.execute("SELECT status, COUNT(*) AS n FROM mail_outbox GROUP BY status")
        else:
            cur = self.con.execute("SELECT status, COUNT(*) AS n FROM mail_outbox WHERE route_id=? GROUP BY status",
                                   (route_id,))
        by = {r["status"]: int(r["n"]) for r in _rows(cur)}
        return {"queued": by.get("QUEUED", 0), "retrying": by.get("RETRY", 0), "dead": by.get("DEAD", 0),
                "sent": by.get("SENT", 0), "discarded": by.get("DISCARDED", 0)}

    def outbox_last_sent_ms(self, route_id: Optional[int]) -> Optional[int]:
        """#56 ``outbound.last_sent_at`` 的源:该路由最后一封投递成功的 ``sent_ms``。"""
        r = self.con.execute("SELECT MAX(sent_ms) FROM mail_outbox WHERE route_id IS ? AND sent_ms IS NOT NULL",
                             (route_id,)).fetchone()
        return int(r[0]) if r and r[0] is not None else None
