from __future__ import annotations
from .queries import _matching
from .rows import insert_record, first_row, all_rows
import json
import sqlite3
from typing import Any, Optional
from .transactions import write_sql
from ..ids import ulid


class EventRecords:

    # ------------------------------------------------------------------ 审计 / outbox
    def _insert_audit(self, c: sqlite3.Connection, *, kind: str, transport: str, actor: str, action: str, account_id: Optional[str],
                      trace_id: Optional[str], result_code: Optional[str], detail: dict[str, Any], now: int) -> int:
        return int(c.execute(
            "INSERT INTO audit_log(ts_ms, kind, transport, actor, action, account_id, trace_id, result_code, detail_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (now, kind, transport, actor, action, account_id, trace_id, result_code, json.dumps(detail, ensure_ascii=False))).lastrowid)

    def insert_audit(self, *, kind: str, transport: str, actor: str, action: str, account_id: Optional[str] = None,
                     trace_id: Optional[str] = None, result_code: Optional[str] = None, detail: Optional[dict[str, Any]] = None,
                     now_ms: Optional[int] = None) -> int:
        with self._tx() as c:
            return self._insert_audit(c, kind=kind, transport=transport, actor=actor, action=action, account_id=account_id,
                                      trace_id=trace_id, result_code=result_code, detail=detail or {}, now=now_ms or self._clock())

    def list_audit(self, action: Optional[str] = None) -> list[dict[str, Any]]:
        condition, params = (" WHERE action=?", (action,)) if action else ("", ())
        return all_rows(self.con.execute(f"SELECT * FROM audit_log{condition} ORDER BY id", params))

    def insert_outbox_event(self, *, event_id: str, target: str, event: str, trace_id: Optional[str], account_id: Optional[str],
                            channel: Optional[str], payload_json: str, now_ms: Optional[int] = None) -> int:
        """target='ws' 的行是规范事件记录(供 WS 按 seq 重放),写入即 delivered;webhook 行留 pending 给投递器(02 §2.2.7)。"""
        now = now_ms or self._clock()
        with self._tx() as c:
            if event == "message" and account_id:
                payload = json.loads(payload_json)
                native = c.execute("SELECT identity_epoch FROM messages WHERE id=? AND account_id=?",
                                   (payload.get("id"), account_id)).fetchone()
                identity = self.native_identity(account_id)
                payload["identity_epoch"] = native[0] if native else identity.get("epoch", 0)
                row = c.execute("SELECT self_uid FROM accounts WHERE id=?", (account_id,)).fetchone()
                payload["native_account_uid"] = str(row[0]) if row else None
                payload_json = json.dumps(payload, ensure_ascii=False)
            values = dict(event_id=event_id, target=target, event=event, ts_ms=now, trace_id=trace_id,
                          account_id=account_id, channel=channel, payload_json=payload_json)
            if target == "ws":
                values.update(status="delivered", delivered_ms=now)
            cur = insert_record(c, "events_outbox", values)
            return int(cur.lastrowid)

    def outbox_seq_bounds(self) -> tuple[Optional[int], Optional[int]]:
        return tuple(self.con.execute("SELECT MIN(seq), MAX(seq) FROM events_outbox WHERE target='ws'").fetchone() or (None, None))

    def purge_outbox_ws(self, older_than_ms: int) -> int:
        with self._tx() as c:
            return c.execute("DELETE FROM events_outbox WHERE target='ws' AND ts_ms < ?", (older_than_ms,)).rowcount

    def replay_outbox(self, since_seq: int, limit: int = 1000) -> list[dict[str, Any]]:
        rows = self.con.execute("SELECT seq, event, ts_ms, trace_id, account_id, channel, payload_json FROM events_outbox "
                                "WHERE target='ws' AND seq > ? AND (event<>'message' OR COALESCE(json_extract(payload_json,'$.identity_epoch'),0)="
                                "COALESCE((SELECT json_extract(value_json,'$.epoch') FROM settings WHERE key='relay.identity.'||events_outbox.account_id),0)) "
                                "AND (event<>'message' OR EXISTS(SELECT 1 FROM messages m WHERE m.id=json_extract(events_outbox.payload_json,'$.id') "
                                "AND m.account_id=events_outbox.account_id AND " + self._current_identity_sql("m") + ")) ORDER BY seq LIMIT ?", (since_seq, limit)).fetchall()
        return [dict(r) | {"payload": json.loads(r["payload_json"])} for r in rows]

    def list_events(self, event: Optional[str] = None, account_id: Optional[str] = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM events_outbox WHERE target='ws'", []
        sql += _matching(params, event=event, account_id=account_id)
        return [dict(r) | {"payload": json.loads(r["payload_json"])} for r in self.con.execute(sql + " ORDER BY seq", params).fetchall()]


class JobRecords:

    # ------------------------------------------------------------------ jobs(02 §3.1;§3.4.9 R-21:凡 202 {job_id} 的端点统一走这张表)
    def job_create(self, *, kind: str, actor: str, params: Optional[dict[str, Any]] = None,
                   account_id: Optional[str] = None, now_ms: Optional[int] = None) -> str:
        now = now_ms or self._clock()
        job_id = ulid(now)
        expires = now + int(self.job_retention_days) * 86_400_000       # #52 `expires_at` 的来源(R4-13:jobs 随产物)
        with self._tx() as c:
            c.execute("INSERT INTO jobs(job_id, kind, account_id, actor, state, params_json, created_ms, updated_ms, expires_ms) "
                      "VALUES (?,?,?,?,'queued',?,?,?,?)",
                      (job_id, kind, account_id, actor, json.dumps(params or {}, ensure_ascii=False), now, now, expires))
        return job_id

    def job_start(self, job_id: str, *, now_ms: Optional[int] = None) -> None:
        now = now_ms or self._clock()
        write_sql(self, "UPDATE jobs SET state='running', attempt_count=attempt_count+1, updated_ms=? WHERE job_id=? AND state='queued'",
                  (now, job_id))

    def job_finish(self, job_id: str, *, ok: bool, result: Optional[dict[str, Any]] = None,
                   error: Optional[dict[str, Any]] = None, now_ms: Optional[int] = None) -> None:
        now = now_ms or self._clock()
        with self._tx() as c:
            c.execute("UPDATE jobs SET state=?, progress=?, result_json=?, error_json=?, updated_ms=? WHERE job_id=?",
                      ("succeeded" if ok else "failed", 100 if ok else 0,
                       json.dumps(result, ensure_ascii=False) if result is not None else None,
                       json.dumps(error, ensure_ascii=False) if error is not None else None, now, job_id))

    def job_get(self, job_id: str) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)))

    def job_inflight(self, kind: str) -> Optional[dict[str, Any]]:
        """#109 的 60 s 防重判据之一:同 kind 还有 queued/running 的行。"""
        return first_row(self.con.execute("SELECT * FROM jobs WHERE kind=? AND state IN ('queued','running') ORDER BY created_ms DESC LIMIT 1",
                             (kind,)))

    def job_last(self, kind: str) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT * FROM jobs WHERE kind=? ORDER BY created_ms DESC LIMIT 1", (kind,)))

    def job_cancel(self, job_id: str, *, actor: str = "token:console", now_ms: Optional[int] = None) -> bool:
        """#108:只取消 ``queued/running``;rowcount==1 判成功(终态由调用方先判并回 409)。"""
        now = now_ms or self._clock()
        with self._tx() as c:
            cur = c.execute("UPDATE jobs SET state='cancelled', updated_ms=? WHERE job_id=? AND state IN ('queued','running')",
                            (now, job_id))
            ok = cur.rowcount == 1
        if ok:
            self.insert_audit(kind="api", transport="http", actor=actor, action="job.cancel", result_code="OK",
                              detail={"job_id": job_id}, now_ms=now)
        return ok
