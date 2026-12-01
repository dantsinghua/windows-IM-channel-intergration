"""Durable mail command admission, result, and receipt transitions."""
from __future__ import annotations

import json

from ..store.rows import all_rows, first_row
from ..store.transactions import write_count
from .codes import ACCEPTED, CONFIRM_REQUIRED, DONE, OP_DENIED, RECEIPT_SKIPPED

DISPATCH_BATCH = 200
_SELECT_PENDING = (
    "SELECT i.*, q.identity_epoch AS dispatch_epoch, q.payload_json, q.result_json"
    " FROM mail_inbox i LEFT JOIN mail_pending_commands q ON q.inbox_id=i.id"
)


class PendingRows:
    def accepted_commands(self, *, now_ms=None, limit=DISPATCH_BATCH):
        sql = _SELECT_PENDING + " WHERE i.status=? AND i.deleted_ms IS NULL"
        args = [ACCEPTED]
        if now_ms is not None:
            sql += " AND COALESCE(q.next_attempt_ms, 0) <= ?"
            args.append(now_ms)
        return all_rows(self.con.execute(sql + " ORDER BY COALESCE(q.next_attempt_ms, 0), i.id LIMIT ?", (*args, limit)))

    def accepted_command(self, inbox_id):
        return first_row(self.con.execute(_SELECT_PENDING + " WHERE i.id=? AND i.status=?", (inbox_id, ACCEPTED)))

    def admit_command(self, inbox_id, *, trace_id, epoch, payload, approved=None, legacy=False, now_ms=None):
        with self._store._tx() as c:
            sql = "UPDATE mail_inbox SET status=?, trace_id=? WHERE id=? AND deleted_ms IS NULL"
            values = [ACCEPTED, trace_id, inbox_id]
            if approved is not None:
                sql += " AND status=? AND confirm_expires_ms>? AND args_digest=? AND body_text IS ? AND attach_json IS ?"
                values.extend((CONFIRM_REQUIRED, now_ms, approved["args_digest"], approved["body_text"], approved["attach_json"]))
            elif legacy:
                sql += (
                    " AND status=? AND NOT EXISTS"
                    " (SELECT 1 FROM mail_pending_commands WHERE inbox_id=mail_inbox.id)"
                )
                values.append(ACCEPTED)
            else:
                sql += " AND status IN ('RECEIVED','PARSE_FAILED','SIG_INVALID','UNSUPPORTED')"
            if c.execute(sql, values).rowcount != 1:
                return False
            c.execute(
                "INSERT INTO mail_pending_commands(inbox_id, identity_epoch, payload_json) VALUES (?,?,?)",
                (inbox_id, epoch, json.dumps(payload, ensure_ascii=False)),
            )
        return True

    def claim_command(self, inbox_id, trace_id):
        # The persisted claim makes an interrupted submission ambiguous even
        # after the bus's command/result retention window has passed.
        return write_count(self._store,
            "UPDATE mail_inbox SET command_id=? WHERE id=? AND status=? AND trace_id=?"
            " AND command_id IS NULL AND deleted_ms IS NULL AND body_text IS NOT NULL"
            " AND EXISTS (SELECT 1 FROM mail_pending_commands WHERE inbox_id=mail_inbox.id)",
            (trace_id, inbox_id, ACCEPTED, trace_id),
        ) == 1

    def release_unsubmitted_command(self, inbox_id, trace_id):
        # Only a failure observed in this submit call may release the claim.
        # On crash, missing bus rows alone are not proof of non-execution.
        write_count(self._store,
            "UPDATE mail_inbox SET command_id=NULL WHERE id=? AND status=? AND command_id=?"
            " AND NOT EXISTS (SELECT 1 FROM commands WHERE trace_id=?)"
            " AND NOT EXISTS (SELECT 1 FROM idempotency WHERE account_id=mail_inbox.account_id"
            " AND idem_key=mail_inbox.idempotency_key AND trace_id=?)",
            (inbox_id, ACCEPTED, trace_id, trace_id, trace_id),
        )

    def note_unverified_result(self, inbox_id):
        write_count(self._store,
            "UPDATE mail_inbox SET reason=coalesce(reason || ';', '') || 'queued_command_result_unverified'"
            " WHERE id=? AND status=? AND instr(coalesce(reason,''), 'queued_command_result_unverified')=0",
            (inbox_id, ACCEPTED),
        )

    def defer_command(self, inbox_id, until_ms):
        write_count(self._store, "UPDATE mail_pending_commands SET next_attempt_ms=? WHERE inbox_id=?", (until_ms, inbox_id))

    def remember_command_result(self, inbox_id, result):
        return write_count(self._store,
            "UPDATE mail_pending_commands SET result_json=COALESCE(result_json, ?) WHERE inbox_id=?",
            (json.dumps(result, ensure_ascii=False), inbox_id),
        ) == 1

    def reject_queued_command(self, inbox_id, reason):
        with self._store._tx() as c:
            changed = c.execute("UPDATE mail_inbox SET status=?, reason=coalesce(reason || ';', '') || ?"
                                " WHERE id=? AND status=?", (OP_DENIED, reason, inbox_id, ACCEPTED)).rowcount
            if changed:
                c.execute("DELETE FROM mail_pending_commands WHERE inbox_id=?", (inbox_id,))

    def complete_queued_command(self, inbox_id, result, *, skipped, receipt, now_ms):
        with self._store._tx() as c:
            changed = c.execute(
                "UPDATE mail_inbox SET status=?, trace_id=?, command_id=?, reason=coalesce(reason || ';', '') || ?"
                " WHERE id=? AND status=? AND deleted_ms IS NULL AND body_text IS NOT NULL"
                " AND EXISTS (SELECT 1 FROM mail_pending_commands WHERE inbox_id=mail_inbox.id AND result_json IS NOT NULL)",
                (RECEIPT_SKIPPED if skipped else DONE, result["trace_id"], result["trace_id"],
                 "done:" + result["code"], inbox_id, ACCEPTED),
            ).rowcount
            if changed:
                if receipt is not None:
                    self.outbox_enqueue_in_tx(c, prepared_mail=receipt, now_ms=now_ms)
                c.execute("DELETE FROM mail_pending_commands WHERE inbox_id=?", (inbox_id,))
        return changed == 1
