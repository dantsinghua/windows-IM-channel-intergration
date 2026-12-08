from __future__ import annotations
from .rows import first_row
from .transactions import write_sql

import json
import math
from typing import Any, Optional
from ..bus.qidian_claim import PREFIX as QIDIAN_CLAIM, RETAIN_KEY


class CommandRecords:

    # ------------------------------------------------------------------ commands / idempotency(bus 用)
    def insert_command(self, *, trace_id: str, account_id: str, op: str, args_json: str, idempotency_key: Optional[str], confirm: bool,
                       timeout_ms: int, transport: str, actor: str, ip: Optional[str], now_ms: int) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO commands(trace_id, account_id, op, args_json, idempotency_key, confirm, timeout_ms, origin_transport, origin_actor, origin_ip, status, submitted_ms, identity_epoch) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,'queued',?,?)",
                      (trace_id, account_id, op, args_json, idempotency_key, 1 if confirm else 0, timeout_ms, transport, actor, ip, now_ms, self._identity_epoch(account_id)))

    def command_started(self, trace_id: str, now_ms: int) -> None:
        write_sql(self, "UPDATE commands SET status='running', started_ms=? WHERE trace_id=?", (now_ms, trace_id))

    def finish_command(self, *, trace_id: str, ok: bool, code: str, data: dict[str, Any], cost_ms: int, source: Optional[str],
                       error_message: Optional[str], retryable: Optional[bool], needs_human: Optional[bool],
                       confirmed_by: Optional[str], confirm_ms: Optional[int], now_ms: int) -> None:
        with self._tx() as c:
            c.execute("UPDATE commands SET status=?, finished_ms=? WHERE trace_id=?", ("done" if ok else "failed", now_ms, trace_id))
            c.execute("INSERT INTO command_results(trace_id, ok, code, data_json, cost_ms, source, error_message, error_retryable, error_needs_human, confirmed_by, confirm_ms, finished_ms) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(trace_id) DO NOTHING",
                      (trace_id, 1 if ok else 0, code, json.dumps(data, ensure_ascii=False), cost_ms, source, error_message,
                       None if retryable is None else int(retryable), None if needs_human is None else int(needs_human), confirmed_by, confirm_ms, now_ms))

    def backfill_confirm_from_message(self, trace_id: str) -> Optional[dict[str, Any]]:
        """B-08:probe 命中后把 command_results.confirmed_by/confirm_ms 从该 trace 的出向行派生回填(只补空、code 不改)。返回那条出向行。"""
        with self._tx() as c:
            m = c.execute("SELECT id, ext_msg_id, confirmed_by, confirmed_ms, source FROM messages WHERE trace_id=? AND dir='out' AND " + self._current_identity_sql(), (trace_id,)).fetchone()
            if m is None or m["confirmed_by"] is None:
                return dict(m) if m else None
            c.execute("UPDATE command_results SET confirmed_by=COALESCE(confirmed_by, ?), confirm_ms=COALESCE(confirm_ms, ?) WHERE trace_id=?",
                      (m["confirmed_by"], m["confirmed_ms"], trace_id))
            return dict(m)

    def get_command_result(self, trace_id: str) -> Optional[dict[str, Any]]:
        r = self.con.execute("SELECT command_results.* FROM command_results JOIN commands USING(trace_id) WHERE trace_id=? AND " + self._current_identity_sql("commands"), (trace_id,)).fetchone()
        return dict(r) | {"data": json.loads(r["data_json"])} if r else None

    def qidian_claims(self, account_id, key):
        if account_id is None:
            return [dict(r) for r in self.con.execute(
                "SELECT * FROM commands WHERE idempotency_key=? AND origin_actor GLOB ?",
                (key, QIDIAN_CLAIM + "*"))]
        return [dict(r) for r in self.con.execute(
            "SELECT * FROM commands WHERE account_id=? AND idempotency_key=? AND origin_actor GLOB ? ORDER BY rowid LIMIT 2",
            (account_id, key, QIDIAN_CLAIM + "*"))]

    def qidian_event_origin(self, db, account_id, session_id, epoch, native_id):
        """No weak match may classify a candidate while its trusted action remains unresolved."""
        candidates = db.execute("""SELECT m.trace_id,a.native_id FROM messages m JOIN commands t USING(trace_id)
            LEFT JOIN qidian_action a USING(trace_id)
            WHERE m.account_id=? AND m.session_id=? AND m.identity_epoch=? AND t.origin_actor GLOB ?
              AND (a.native_id=? OR m.state IN ('SENDING','UNCONFIRMED'))""",
            (account_id, session_id, epoch, QIDIAN_CLAIM+"*", native_id)).fetchall()
        unresolved = False
        for row in candidates:
            proof = self.qidian_action_proof(row["trace_id"])
            if proof and proof["ext_msg_id"] == native_id:
                return "rpa"
            unresolved = not proof or unresolved
        return "pending" if unresolved else None

    def recent_qidian_actions(self, account_id, epoch, limit):
        return [dict(r) for r in self.con.execute("""SELECT a.rowid AS proof_seq,c.idempotency_key AS command_id,
            COALESCE(n.rowid,0) AS native_seq FROM qidian_action a JOIN commands c USING(trace_id)
            LEFT JOIN messages n ON n.account_id=c.account_id AND n.identity_epoch=c.identity_epoch
                AND n.ext_msg_id=a.native_id WHERE c.account_id=? AND c.identity_epoch=?
            ORDER BY a.rowid DESC LIMIT ?""", (account_id,epoch,limit))]

    def record_qidian_tap(self, trace_id, tapped_at):
        """Record a focus-checked native UI tap when no private atomic commit hook is installed."""
        if type(tapped_at) not in (int, float) or not math.isfinite(tapped_at) or tapped_at <= 0:
            raise ValueError("invalid_qidian_tap_receipt")
        with self._tx() as c:
            original = c.execute(
                "SELECT c.account_id, c.identity_epoch, c.started_ms, p.session_id, p.text_hash "
                "FROM commands c JOIN messages p ON p.trace_id=c.trace_id "
                "WHERE c.trace_id=? AND c.op='send_text' AND c.origin_actor GLOB ? "
                "AND p.account_id=c.account_id AND p.identity_epoch=c.identity_epoch "
                "AND p.dir='out' AND p.ext_msg_id IS NULL",
                (trace_id, QIDIAN_CLAIM + "*"),
            ).fetchone()
            if not original or original["started_ms"] is None or not original["text_hash"]:
                raise ValueError("unknown_qidian_action_trace")
            record = {
                "trace_id": trace_id,
                "account_id": original["account_id"],
                "session_id": original["session_id"],
                "identity_epoch": int(original["identity_epoch"]),
                "started_ms": int(original["started_ms"]),
                "tapped_at": float(tapped_at),
                "text_hash": original["text_hash"],
                "status": "pending",
            }
            c.execute(
                "INSERT OR REPLACE INTO settings(key, value_json, updated_ms, updated_by) VALUES(?,?,?,?)",
                ("qidian.tap." + trace_id, json.dumps(record, ensure_ascii=False), self._clock(), "system:qidian_tap"),
            )
            self._reconcile_qidian_taps(c, original["account_id"], original["session_id"], int(original["identity_epoch"]))

    def _qidian_tap_window_ms(self, tap: dict[str, Any]) -> tuple[int, int]:
        low = max((int(tap["started_ms"]) // 1000) * 1000, (int(tap["tapped_at"]) - 2) * 1000)
        span_s = max(15, int(getattr(self, "out_merge_window_ms", 60_000)) // 1000)
        high = (int(tap["tapped_at"]) + span_s + 1) * 1000
        return low, high

    def _reconcile_qidian_taps(self, c, account_id: str, session_id: str, epoch: int) -> None:
        tap_rows = c.execute("SELECT key, value_json FROM settings WHERE key LIKE 'qidian.tap.%'").fetchall()
        pending: list[tuple[str, dict[str, Any]]] = []
        for row in tap_rows:
            try:
                data = json.loads(row["value_json"])
            except (TypeError, ValueError):
                continue
            if (isinstance(data, dict) and data.get("status") == "pending"
                    and data.get("account_id") == account_id and data.get("session_id") == session_id
                    and data.get("identity_epoch") == epoch and isinstance(data.get("trace_id"), str)):
                if c.execute("SELECT 1 FROM qidian_action WHERE trace_id=?", (data["trace_id"],)).fetchone():
                    continue
                pending.append((row["key"], data))
        if not pending:
            return
        natives = c.execute(
            """SELECT id, ext_msg_id, ts_ms, text_hash FROM messages n
               WHERE n.account_id=? AND n.session_id=? AND n.identity_epoch=?
                 AND n.channel='qidian' AND n.source='qidian_db' AND n.dedup_kind='native'
                 AND n.dir='out' AND n.type='text' AND n.is_self=1 AND n.trace_id IS NULL
                 AND n.ext_msg_id IS NOT NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM qidian_action b JOIN commands t ON t.trace_id=b.trace_id
                     WHERE b.native_id=n.ext_msg_id AND t.account_id=n.account_id AND t.identity_epoch=n.identity_epoch
                 )""",
            (account_id, session_id, epoch),
        ).fetchall()
        if not natives:
            return
        for key, tap in pending:
            low, high = self._qidian_tap_window_ms(tap)
            matching_natives = [
                n for n in natives
                if n["text_hash"] == tap.get("text_hash") and low <= n["ts_ms"] < high
            ]
            if len(matching_natives) != 1:
                continue
            cand = matching_natives[0]
            competing_taps = [
                other for _, other in pending
                if other.get("text_hash") == cand["text_hash"]
                and self._qidian_tap_window_ms(other)[0] <= cand["ts_ms"] < self._qidian_tap_window_ms(other)[1]
            ]
            if len(competing_taps) != 1:
                continue
            occurred_at = int(cand["ts_ms"] // 1000)
            c.execute("INSERT OR IGNORE INTO qidian_action VALUES(?,?,?)",
                      (tap["trace_id"], cand["ext_msg_id"], occurred_at))
            c.execute(
                "UPDATE settings SET value_json=?, updated_ms=? WHERE key=?",
                (json.dumps({**tap, "status": "confirmed", "ext_msg_id": cand["ext_msg_id"]}, ensure_ascii=False),
                 self._clock(), key),
            )
            self._update_qidian_placeholders(c, account_id, epoch, cand["ext_msg_id"])

    def record_qidian_action(self, trace_id, native_id, occurred_at):
        """Trusted action receipt. Never expose this interface to HTTP, mail or a poller."""
        if (not isinstance(native_id, str) or not native_id or len(native_id) > 512 or "\0" in native_id
                or type(occurred_at) not in (int, float) or not math.isfinite(occurred_at) or occurred_at <= 0):
            raise ValueError("invalid_qidian_action_receipt")
        with self._tx() as c:
            original = c.execute("SELECT account_id,identity_epoch FROM commands WHERE trace_id=? AND op='send_text' AND origin_actor GLOB ?",
                                 (trace_id, QIDIAN_CLAIM + "*")).fetchone()
            if not original:
                raise ValueError("unknown_qidian_action_trace")
            c.execute("INSERT OR IGNORE INTO qidian_action VALUES(?,?,?)", (trace_id, native_id, occurred_at))
            self._update_qidian_placeholders(c, original["account_id"], original["identity_epoch"], native_id)

    def qidian_action_conflicted(self, trace_id):
        return bool(self.con.execute("""SELECT 1 FROM qidian_action a JOIN commands c USING(trace_id)
            WHERE a.trace_id=? AND ((SELECT COUNT(*) FROM qidian_action b WHERE b.trace_id=a.trace_id)>1
                OR EXISTS(SELECT 1 FROM qidian_action b JOIN commands d USING(trace_id)
                    WHERE b.native_id=a.native_id AND b.trace_id<>a.trace_id
                    AND c.account_id=d.account_id AND c.identity_epoch=d.identity_epoch)) LIMIT 1""",
            (trace_id,)).fetchone())

    def _update_qidian_placeholders(self, db, account_id, epoch, native_id):
        for row in db.execute("""SELECT DISTINCT a.trace_id FROM qidian_action a JOIN commands c USING(trace_id)
                WHERE c.account_id=? AND c.identity_epoch=? AND a.native_id=?""", (account_id, epoch, native_id)):
            proof = self.qidian_action_proof(row["trace_id"])
            if proof:
                db.execute("UPDATE messages SET state='DELIVERED' WHERE trace_id=? AND dir='out' AND ext_msg_id IS NULL",
                           (row["trace_id"],))
            else:
                db.execute("UPDATE messages SET state='UNCONFIRMED' WHERE trace_id=? AND state='DELIVERED' AND ext_msg_id IS NULL",
                           (row["trace_id"],))

    def qidian_action_proof(self, trace_id):
        """Join both directions in one snapshot; a callback or readback alone cannot confirm."""
        return first_row(self.con.execute("""
            SELECT n.id AS message_id, n.ext_msg_id, a.occurred_at, 'qidian_action' AS confirmed_by
            FROM commands c JOIN messages p ON p.trace_id=c.trace_id
            JOIN qidian_action a ON a.trace_id=c.trace_id
            JOIN messages n ON n.account_id=c.account_id AND n.ext_msg_id=a.native_id
            WHERE c.trace_id=? AND c.origin_actor GLOB ? AND p.identity_epoch=c.identity_epoch
              AND p.account_id=c.account_id AND p.idempotency_key=c.idempotency_key
              AND n.identity_epoch=c.identity_epoch AND n.session_id=p.session_id
              AND n.dir='out' AND n.type='text' AND n.text_hash=p.text_hash AND n.source='qidian_db'
              AND n.channel='qidian' AND n.dedup_kind='native' AND n.is_self=1 AND n.trace_id IS NULL
              AND c.started_ms IS NOT NULL AND n.ts_ms >= (c.started_ms / 1000)*1000
              AND n.ts_ms >= (CAST(a.occurred_at AS INTEGER)-2)*1000
              AND n.ts_ms < (CAST(a.occurred_at AS INTEGER)+15)*1000
              AND (SELECT count(*) FROM qidian_action WHERE trace_id=c.trace_id)=1
              AND (SELECT count(*) FROM qidian_action b JOIN commands t ON t.trace_id=b.trace_id
                   WHERE b.native_id=a.native_id AND t.account_id=c.account_id AND t.identity_epoch=c.identity_epoch)=1
            """, (trace_id, QIDIAN_CLAIM + "*")))

    def idem_get(self, account_id: str, key: str) -> Optional[dict[str, Any]]:
        r = self.con.execute("SELECT * FROM idempotency WHERE account_id=? AND idem_key=?", (account_id, key)).fetchone()
        if r and r["identity_epoch"] != self._identity_epoch(account_id):
            # The former identity's unresolved native action remains fenced.
            return {**dict(r), "status": "IDENTITY_FENCED", "result_code": None}
        return dict(r) if r else None

    def idem_claim(self, *, account_id: str, key: str, op: str, args_hash: str, trace_id: str, now_ms: int, ttl_days: int,
                   retain_key: bool = False) -> bool:
        """行级 claim:不存在才写 SENDING(§2.3.1 ③);返回 True = 本次抢到。"""
        with self._tx() as c:
            return c.execute("INSERT INTO idempotency(account_id, idem_key, op, args_hash, status, trace_id, created_ms, updated_ms, expires_ms, identity_epoch) "
                            "VALUES (?,?,?,?,'SENDING',?,?,?,?,?) ON CONFLICT(account_id, idem_key) DO NOTHING",
                            (account_id, key, op, args_hash, trace_id, now_ms, now_ms,
                             RETAIN_KEY if retain_key else now_ms + ttl_days * 86400 * 1000, self._identity_epoch(account_id))).rowcount == 1

    def idem_finish(self, *, account_id: str, key: str, status: str, result_code: Optional[str], now_ms: int) -> None:
        with self._tx() as c:
            c.execute("UPDATE idempotency SET status=?, result_code=?, updated_ms=? WHERE account_id=? AND idem_key=? AND " + self._current_identity_sql("idempotency"),
                      (status, result_code, now_ms, account_id, key))

    def idem_delete(self, account_id: str, key: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM idempotency WHERE account_id=? AND idem_key=? AND expires_ms<>? AND "
                      + self._current_identity_sql("idempotency"), (account_id, key, RETAIN_KEY))

    def abandon_inflight(self, now_ms: int) -> int:
        """02 §2.6 崩溃恢复:queued/running 指令一律 failed + INTERNAL;对应 SENDING 幂等行改 ABANDONED。"""
        with self._tx() as c:
            rows = c.execute("SELECT trace_id, account_id, idempotency_key FROM commands WHERE status IN ('queued','running')").fetchall()
            for r in rows:
                c.execute("UPDATE commands SET status='failed', finished_ms=? WHERE trace_id=?", (now_ms, r["trace_id"]))
                c.execute("INSERT INTO command_results(trace_id, ok, code, data_json, cost_ms, error_message, error_retryable, error_needs_human, finished_ms) "
                          "VALUES (?,0,'INTERNAL','{}',0,'Agent 重启,指令未完成',1,0,?) ON CONFLICT(trace_id) DO NOTHING", (r["trace_id"], now_ms))
            c.execute("UPDATE idempotency SET status='ABANDONED', updated_ms=? WHERE status='SENDING'", (now_ms,))
            return len(rows)
