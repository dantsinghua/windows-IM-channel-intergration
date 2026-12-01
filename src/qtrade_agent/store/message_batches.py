from __future__ import annotations
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

from ..ids import ulid
from ..models import Message
from ..retention import DAY_MS, MESSAGE_DAYS_SQL, retention_upper_cap
from .message_merging import MessageMerging, IngestResult
from .message_readback import MessageReadback
from .queries import StoreQueries

_CAPTURE_OWNERS = """FROM native_capture_source n LEFT JOIN accounts a ON a.id=n.account_id
    LEFT JOIN sessions s ON s.id=json_extract(n.payload_json,'$.session_id')
    AND s.account_id=n.account_id AND s.identity_epoch=n.identity_epoch"""


@dataclass(frozen=True)
class CursorUpdate:
    owner: str
    kind: str
    value_int: Optional[int]
    value: Optional[str] = None
    native_account_uid: Optional[str] = None


@dataclass(frozen=True)
class Cursor:
    owner: str
    kind: str
    value: Optional[str]
    value_int: Optional[int]
    updated_ms: int

    def value_json(self) -> dict[str, Any]:
        try:
            return json.loads(self.value) if self.value else {}
        except ValueError:
            return {}


class MessageBatches(MessageMerging, MessageReadback, StoreQueries):

    def ingest(self, msg: Message, *, now_ms: Optional[int] = None) -> IngestResult:
        with self.write_guard("store.ingest"), self._tx() as c:
            return self._ingest_one(c, msg, now_ms or self._clock())

    def ingest_batch(self, msgs: list[Message], cursor_update: CursorUpdate | tuple[CursorUpdate, ...] | None = None,
                     *, now_ms: Optional[int] = None) -> list[tuple[bool, bool, Message]]:
        """一个事务:sessions → messages → cursors;空批只推游标,不早退(R6-41)。"""
        now = now_ms or self._clock()
        with self.write_guard("store.ingest_batch"), self._tx() as c:
            return self._ingest_with_cursor(c, msgs, cursor_update, now)

    def _ingest_with_cursor(self, c, msgs, cursor, now, plan=None):
        updates = (cursor,) if isinstance(cursor, CursorUpdate) else (cursor or ())
        for update in updates:
            self._verify_native_uid(c, update.owner, update.native_account_uid)
        results = []
        for msg in msgs:
            if (plan is not None and plan.cfg is not None and (msg.dir == 'in' or msg.state == 'DELIVERED')
                    and (not getattr(msg, '_native_account_uid', None) or not msg.ext_msg_id)):
                raise ValueError('delivery_native_identity_required')
            result = self._ingest_one(c, msg, now)
            msg.id = result.id
            results.append((result.inserted, result.changed, msg))
        for update in updates:
            self._cursor_set(c, update.owner, update.kind, update.value_int, update.value, now)
        return results

    # -- 内部:同一事务内的各步
    def _delivery_message_in_tx(self, c, mid, plan, now):
        from ..events import Events
        from ..mail.delivery import message_fact, obligation_in_tx
        fact = message_fact(self, c, mid, plan)
        row, _, _, payload, _ = fact
        # Both writers only read this payload; callbacks receive it after commit.
        frame = Events.emit_in_tx(c, event_id=ulid(now), payload=payload,
                                 targets=plan.targets, now_ms=now, trace_id=row['trace_id'])
        obligation_in_tx(self, c, mid, plan, now, fact=fact)
        return frame

    def ingest_delivery_batch(self, msgs, cursor_update=None, *, plan, now_ms, native_scope=None):
        from ..mail.delivery import verify_plan
        with self.write_guard('store.ingest_delivery_batch'), self._tx() as c:
            if native_scope is not None:
                account, uid, epoch = native_scope
                actor = c.execute("SELECT enabled,deleted_ms,state FROM accounts WHERE id=?", (account,)).fetchone()
                if (actor is None or not actor["enabled"] or actor["deleted_ms"] is not None
                        or actor["state"] not in ("running", "degraded")):
                    raise ValueError("Account no longer eligible for native delivery")
                self._verify_native_uid(c, account, uid)
                if self._identity_epoch(account) != epoch:
                    raise ValueError("Delivery identity changed before commit")
            verify_plan(c, plan)
            results = self._ingest_with_cursor(c, msgs, cursor_update, now_ms, plan)
            frames = [self._delivery_message_in_tx(c, msg.id, plan, now_ms)
                      for inserted, changed, msg in results if inserted or changed]
        return results, frames

    def capture_text_for(self, account_id, session_id):
        from ..mail.delivery import capture_enabled
        return capture_enabled(self, self.con, account_id, session_id)

    def _upsert_session(self, c: sqlite3.Connection, msg: Message, now: int) -> None:
        s = msg.session
        name = s.name or s.native_id
        c.execute(
            "INSERT INTO sessions(id, account_id, channel, native_id, name, kind, last_msg_ms, msg_count, first_seen_ms, created_ms, updated_ms, identity_epoch) "
            "VALUES (?,?,?,?,?,?,?,0,?,?,?,?) "
            "ON CONFLICT(account_id, native_id) DO UPDATE SET "
            "  identity_epoch=excluded.identity_epoch, name = CASE WHEN excluded.identity_epoch<>sessions.identity_epoch OR excluded.name <> excluded.native_id THEN excluded.name ELSE sessions.name END, "
            "  first_seen_ms=CASE WHEN excluded.identity_epoch<>sessions.identity_epoch THEN excluded.first_seen_ms ELSE sessions.first_seen_ms END, "
            "  msg_count=CASE WHEN excluded.identity_epoch<>sessions.identity_epoch THEN 0 ELSE sessions.msg_count END, "
            "  last_msg_ms=CASE WHEN excluded.identity_epoch<>sessions.identity_epoch THEN excluded.last_msg_ms ELSE MAX(COALESCE(sessions.last_msg_ms,0),excluded.last_msg_ms) END, updated_ms=excluded.updated_ms",
            (s.id, msg.account_id, msg.channel, s.native_id, name, s.kind, msg.ts_ms, msg.ts_ms, now, now, self._identity_epoch(msg.account_id)))

    # ------------------------------------------------------------------ 游标
    def cursor_get(self, owner: str, kind: str) -> Optional[Cursor]:
        r = self.con.execute("SELECT owner, kind, value, value_int, updated_ms FROM cursors WHERE owner=? AND kind=?", (self._cursor_owner(owner), kind)).fetchone()
        return Cursor(*r) if r else None

    def cursors_list(self, owner: str, kind_prefix: str) -> list[Cursor]:
        rows = self.con.execute("SELECT owner, kind, value, value_int, updated_ms FROM cursors WHERE owner=? AND kind LIKE ? ORDER BY kind",
                                (self._cursor_owner(owner), kind_prefix + "%")).fetchall()
        return [Cursor(*r) for r in rows]

    def _cursor_owner(self, owner: str) -> str:
        epoch = self._identity_epoch(owner)
        return owner + ":identity:" + str(epoch) if epoch else owner

    def _cursor_set(self, c: sqlite3.Connection, owner: str, kind: str, value_int: Optional[int], value: Optional[str], now: int) -> None:
        c.execute("INSERT INTO cursors(owner, kind, value, value_int, updated_ms) VALUES (?,?,?,?,?) "
                  "ON CONFLICT(owner, kind) DO UPDATE SET value=excluded.value, value_int=excluded.value_int, updated_ms=excluded.updated_ms",
                  (self._cursor_owner(owner), kind, value, value_int, now))

    def cursor_set(self, owner: str, kind: str, value_int: Optional[int], value: Optional[str] = None, *, native_account_uid: Optional[str] = None) -> None:
        with self._tx() as c:
            self._verify_native_uid(c, owner, native_account_uid)
            self._cursor_set(c, owner, kind, value_int, value, self._clock())

    def qidian_bootstrap_rebase(self, account_id: str, new_uin: str, *, old_uin: Optional[str], now_ms: int, native_account_uid: Optional[str] = None) -> int:
        """06 §2.9.5 ③:删旧水位 + 写新基准 **同一事务**;换号(old_uin 非空)时先记审计 ``qidian.rebootstrap``(R6-50)。返回删掉的水位行数。"""
        with self._tx() as c:
            self._verify_native_uid(c, account_id, native_account_uid)
            deleted = 0
            if old_uin is not None:
                deleted = c.execute("SELECT COUNT(*) FROM cursors WHERE owner=? AND kind LIKE 'qidian_rowid:%'", (self._cursor_owner(account_id),)).fetchone()[0]
                self._insert_audit(c, kind="system", transport="system", actor="system:qidian_adapter", action="qidian.rebootstrap",
                                   account_id=account_id, trace_id=None, result_code="OK",
                                   detail={"old_uin": old_uin, "new_uin": new_uin, "deleted_cursors": deleted}, now=now_ms)
                c.execute("DELETE FROM cursors WHERE owner=? AND kind LIKE 'qidian_rowid:%'", (self._cursor_owner(account_id),))
            self._cursor_set(c, account_id, "qidian_bootstrap", now_ms, new_uin, now_ms)
            return deleted

    def _ensure_native_capture_source(self) -> None:
        """Add a local recovery outbox without changing the legacy schema version."""
        with self._tx() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS native_capture_source(
                seq INTEGER PRIMARY KEY AUTOINCREMENT,message_id TEXT NOT NULL,account_id TEXT NOT NULL,
                native_uid TEXT NOT NULL,identity_epoch INTEGER NOT NULL,ext_msg_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,fingerprint TEXT NOT NULL,historical INTEGER NOT NULL DEFAULT 0,
                created_ms INTEGER NOT NULL)""")
            connection.execute("CREATE INDEX IF NOT EXISTS ix_native_capture_identity ON native_capture_source(account_id,native_uid,identity_epoch,ext_msg_id,seq)")

    def capture_source_bounds(self) -> tuple[Optional[int], Optional[int]]:
        return tuple(self.con.execute("SELECT MIN(seq),MAX(seq) FROM native_capture_source").fetchone())

    def capture_sources(self, after_seq: int, limit: int = 200) -> list[dict[str, Any]]:
        if type(after_seq) is not int or after_seq < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("native_capture_source_query_invalid")
        return [dict(row) for row in self.con.execute(
            "SELECT seq,message_id,account_id,native_uid,identity_epoch,ext_msg_id,payload_json,historical "
            "FROM native_capture_source WHERE seq>? ORDER BY seq LIMIT ?", (after_seq, limit)).fetchall()]

    def capture_source_expired(self, seq: int, *, now_ms: int, source_ts_ms: Optional[int] = None) -> Optional[bool]:
        """Recovery uses source time, never local-row presence or consumer ACK."""
        row = self.con.execute(f"""SELECT n.payload_json,{MESSAGE_DAYS_SQL} AS retention_days
            {_CAPTURE_OWNERS}
            WHERE n.seq=?""", (self.capture_retention_days,
                self.retention_critical_cap if self.retention_critical_cap is not None else 30,seq)).fetchone()
        if row is None:
            return None  # Missing proof is not evidence of expiration.
        payload = json.loads(row[0])
        stamp = payload["ts_ms"] if source_ts_ms is None else min(payload["ts_ms"], source_ts_ms)
        return (payload.get("expired") is True or
                stamp < now_ms - row["retention_days"] * DAY_MS)

    def expire_capture_sources(self, *, now_ms: int, days: int, limit: int, cleanup_cap: Optional[int] = None) -> int:
        """Scrub one batch, retaining source identity, fingerprint and highwater."""
        with self._tx() as connection:
            self.capture_retention_days = min(30, days)
            rows = connection.execute(f"""SELECT n.seq,json_extract(n.payload_json,'$.ts_ms') AS ts_ms
                {_CAPTURE_OWNERS}
                WHERE json_extract(n.payload_json,'$.expired') IS NOT 1
                  AND json_extract(n.payload_json,'$.ts_ms') < ? - {MESSAGE_DAYS_SQL} * ?
                ORDER BY n.seq LIMIT ?""", (now_ms,self.capture_retention_days,
                    retention_upper_cap(self.retention_critical_cap, cleanup_cap),DAY_MS,limit)).fetchall()
            for row in rows:
                connection.execute("UPDATE native_capture_source SET payload_json=? WHERE seq=?",
                    (json.dumps({"expired": True, "ts_ms": row["ts_ms"]}), row["seq"]))
        return len(rows)

    def _append_capture_source(self, connection, message_id: str, now: int, *, historical=False) -> Optional[int]:
        row = connection.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None or row["channel"] != "wechat" or row["source"] != "chatlog" or not row["ext_msg_id"]:
            return None
        account = connection.execute("SELECT self_uid,enabled,deleted_ms,state FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
        if (account is None or not account["self_uid"] or not account["enabled"] or account["deleted_ms"] is not None
                or account["state"] not in ("running", "degraded")
                or row["identity_epoch"] != self._identity_epoch(row["account_id"])):
            return None
        session = connection.execute("SELECT id,native_id,kind,name FROM sessions WHERE id=?", (row["session_id"],)).fetchone()
        if session is None:
            raise ValueError("native_capture_session_missing")
        payload = {key: value for key, value in dict(row).items() if key not in ("raw_ref", "reply_json")}
        payload.update(native_account_uid=account["self_uid"], session=dict(session))
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        fingerprint = hashlib.sha256(encoded.encode("utf8")).hexdigest()
        scope = (row["account_id"], account["self_uid"], row["identity_epoch"], row["ext_msg_id"])
        previous = connection.execute(
            "SELECT seq,fingerprint,payload_json FROM native_capture_source WHERE account_id=? AND native_uid=? AND identity_epoch=? AND ext_msg_id=? ORDER BY seq DESC LIMIT 1",
            scope).fetchone()
        if previous and (previous["fingerprint"] == fingerprint or json.loads(previous["payload_json"]).get("expired") is True):
            return int(previous["seq"])
        return int(connection.execute("""INSERT INTO native_capture_source(
            message_id,account_id,native_uid,identity_epoch,ext_msg_id,payload_json,fingerprint,historical,created_ms)
            VALUES(?,?,?,?,?,?,?,?,?)""", (message_id, *scope, encoded, fingerprint, int(historical), now)).lastrowid)

    def register_capture_source(self, message_id: str, *, account_id: str, expected_uid: str,
                                expected_epoch: int, expected_ext: str) -> int:
        """Register one externally authorized, verified historical native fact."""
        if (not isinstance(expected_uid, str) or not expected_uid or type(expected_epoch) is not int
                or expected_epoch < 0 or not isinstance(expected_ext, str) or not expected_ext):
            raise ValueError("native_capture_registration_invalid")
        with self._tx() as connection:
            self._verify_native_uid(connection, account_id, expected_uid)
            row = connection.execute("SELECT account_id,identity_epoch,ext_msg_id FROM messages WHERE id=?", (message_id,)).fetchone()
            if (row is None or row["account_id"] != account_id or row["identity_epoch"] != expected_epoch
                    or row["ext_msg_id"] != expected_ext or self._identity_epoch(account_id) != expected_epoch):
                raise ValueError("native_capture_registration_changed")
            seq = self._append_capture_source(connection, message_id, self._clock(), historical=True)
            if seq is None:
                raise ValueError("native_capture_registration_not_native")
            return seq
