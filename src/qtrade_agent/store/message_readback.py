from __future__ import annotations
import hashlib
import json
import sqlite3
from typing import Any, Optional
from ..models import Message


class MessageReadback:

    def _append_readback_frame(self, c, mid, plan, now, frames):
        frame = self._delivery_message_in_tx(c, mid, plan, now)
        if frames is not None:
            frames.append(frame)

    def bind_out_by_trace_id(self, trace_id: str, ext_msg_id: str, confirmed_by: str, *, now_ms: Optional[int] = None,
                             plan=None, committed_frames=None) -> Optional[str]:
        """06 §2.12 QQ 行「``get_msg`` 存在 ⇒ **直接绑定该行** ``ext_msg_id``」的唯一入口。

        QQ 是三通道里唯一手里有**确定** ``message_id`` 的,走 ``store.ingest`` 的模糊合并(fingerprint / 同会话
        同 ``norm(text)`` + 时间窗)会把确定性降级:``capture_text=false`` 且出向行 ``ts`` 与 ``get_msg.time`` 跨秒时
        两支判据都不成立 ⇒ 该行恒 ``UNCONFIRMED``。返回被绑定的 ``messages.id``;没有该 trace 的 ``SENDING`` 出向行回 ``None``。"""
        now = now_ms or self._clock()
        with self._tx() as c:
            if plan is not None:
                from ..mail.delivery import verify_plan
                verify_plan(c, plan)
            r = c.execute("SELECT id FROM messages WHERE trace_id=? AND dir='out' AND state='SENDING' AND " + self._current_identity_sql() + " ORDER BY ts_ms DESC LIMIT 1",
                          (trace_id,)).fetchone()
            if r is None:
                return None
            c.execute("UPDATE messages SET ext_msg_id=?, state='DELIVERED', confirmed_by=?, confirmed_ms=? WHERE id=?",
                      (ext_msg_id, confirmed_by, now, r["id"]))
            if plan is not None:
                self._append_readback_frame(c, r['id'], plan, now, committed_frames)
            return str(r["id"])

    def bind_wechat_readback(self, trace_id: str, msg: Message, *, now_ms: int,
                             readback_record: Optional[dict[str, Any]] = None, plan=None, committed_frames=None) -> Optional[str]:
        """Bind verified native readback to exactly one current-identity send, never by text/time proximity."""
        if (not trace_id or msg.channel != "wechat" or msg.source != "chatlog" or msg.dir != "out"
                or msg.self is not True or msg.state != "DELIVERED" or msg.dedup_kind != "native"
                or msg.type != "text" or not isinstance(msg.text, str) or not msg.text
                or not isinstance(msg.ext_msg_id, str) or not msg.ext_msg_id
                or msg.trace_id not in (None, trace_id) or msg.session.account_id != msg.account_id
                or type(msg.ts_ms) is not int or msg.ts_ms <= 0):
            return None
        native_id, separator, native_seq = msg.ext_msg_id.rpartition(":")
        if (not separator or native_id != msg.session.native_id or not native_seq.isascii()
                or not native_seq.isdecimal() or int(native_seq) <= 0):
            return None
        text_hash = hashlib.sha256(msg.text.encode("utf-8")).hexdigest()

        def same_body(row: sqlite3.Row) -> bool:
            return row["type"] == msg.type and row["text_hash"] == text_hash and (row["text"] is None or row["text"] == msg.text)

        with self.write_guard("store.bind_wechat_readback"), self._tx() as c:
            if plan is not None:
                from ..mail.delivery import verify_plan
                verify_plan(c, plan)
            record_key = "wechat.readback." + trace_id
            if readback_record is not None:
                if not isinstance(readback_record, dict) or readback_record.get("status") != "pending":
                    return None
                try:
                    snapshot = json.loads(json.dumps(readback_record, ensure_ascii=False))
                    persisted = c.execute("SELECT value_json FROM settings WHERE key=?", (record_key,)).fetchone()
                    persisted_obj = json.loads(persisted["value_json"]) if persisted is not None else None
                except (TypeError, ValueError):
                    return None
                if not isinstance(persisted_obj, dict) or persisted_obj != snapshot:
                    return None
                confirmed_json = json.dumps({**snapshot, "status": "confirmed"}, ensure_ascii=False)
            def mark_confirmed():
                if readback_record is not None:
                    c.execute("UPDATE settings SET value_json=?, updated_ms=?, updated_by=? WHERE key=?",
                              (confirmed_json, now_ms, "system:wechat_adapter", record_key))

            expected_uid = getattr(msg, "_native_account_uid", None)
            account = c.execute("SELECT self_uid, channel FROM accounts WHERE id=?", (msg.account_id,)).fetchone()
            if (not isinstance(expected_uid, str) or not expected_uid or account is None
                    or account["channel"] != "wechat" or account["self_uid"] != expected_uid):
                return None
            targets = c.execute("SELECT * FROM messages WHERE trace_id=? AND channel='wechat' AND dir='out' AND "
                                + self._current_identity_sql() + " LIMIT 2", (trace_id,)).fetchall()
            if len(targets) != 1:
                return None
            target = targets[0]
            if (target["account_id"] != msg.account_id or target["session_id"] != msg.session_id
                    or not target["is_self"] or not same_body(target)):
                return None
            if target["ext_msg_id"] is not None:
                if (target["ext_msg_id"] == msg.ext_msg_id and target["state"] == "DELIVERED"
                        and target["confirmed_by"] == "chatlog"):
                    mark_confirmed()
                    msg.id = target["id"]
                    return str(target["id"])
                return None
            if target["state"] not in ("SENDING", "UNCONFIRMED"):
                return None
            native = c.execute("SELECT * FROM messages WHERE account_id=? AND ext_msg_id=? AND "
                               + self._current_identity_sql(), (msg.account_id, msg.ext_msg_id)).fetchone()
            if native is not None and (native["trace_id"] is not None or native["idempotency_key"] is not None
                    or native["session_id"] != msg.session_id or native["channel"] != "wechat"
                    or native["dir"] != "out" or native["is_self"] != 1 or native["source"] != "chatlog"
                    or native["state"] != "DELIVERED" or native["dedup_kind"] != "native" or not same_body(native)):
                return None

            # Copy every persisted native field, including media/revocation/ASR facts, before removing its duplicate.
            values = dict(native) if native is not None else self._row_values(msg, now_ms)
            for key in ("id", "trace_id", "idempotency_key"):
                values.pop(key, None)
            values.update(state="DELIVERED", confirmed_by="chatlog", confirmed_ms=now_ms)
            if native is not None:
                c.execute('UPDATE mail_delivery_obligation SET local_message_id=? WHERE local_message_id=?',
                          (target['id'], native['id']))
                c.execute("DELETE FROM messages WHERE id=?", (native["id"],))
            c.execute("UPDATE messages SET " + ",".join(f"{key}=?" for key in values) + " WHERE id=?",
                      (*values.values(), target["id"]))
            self._upsert_session(c, msg, now_ms)
            c.execute("UPDATE sessions SET msg_count=msg_count-?, last_msg_ms=(SELECT MAX(ts_ms) FROM messages "
                      "WHERE session_id=? AND " + self._current_identity_sql() + ") WHERE id=?",
                      (1 if native is not None else 0, msg.session_id, msg.session_id))
            if native is not None:
                self._insert_audit(c, kind="system", transport="system", actor="system:wechat_adapter",
                                   action="wechat.readback.merge", account_id=msg.account_id, trace_id=trace_id,
                                   result_code="DELIVERED", detail={"message_id": target["id"], "merged_message_id": native["id"],
                                                                    "ext_msg_id": msg.ext_msg_id}, now=now_ms)
            mark_confirmed()
            msg.id = target["id"]
            msg.trace_id = trace_id
            msg.idempotency_key = target["idempotency_key"]
            msg.received_ms = values["received_ms"]
            self._append_capture_source(c, str(target["id"]), now_ms)
            if plan is not None:
                self._append_readback_frame(c, target['id'], plan, now_ms, committed_frames)
            else:
                from ..mail.delivery import obligation_in_tx, plan_for
                obligation_in_tx(self, c, target['id'], plan_for(self), now_ms)
            return str(target["id"])

    def confirmed_outbound_for_trace(self, trace_id: str) -> Optional[dict[str, Any]]:
        """Exact immutable trace correlation only; never writes or matches text/time."""
        proof = self.qidian_action_proof(trace_id)
        if proof:
            row = self.con.execute("""SELECT n.*,c.idempotency_key AS original_key FROM messages n JOIN commands c
                ON c.trace_id=? AND c.account_id=n.account_id AND c.identity_epoch=n.identity_epoch
                WHERE n.id=? AND """ + self._current_identity_sql("n"), (trace_id,proof["message_id"])).fetchone()
            if row:
                return {**dict(row), "trace_id":trace_id, "idempotency_key":row["original_key"],
                        "confirmed_by":proof["confirmed_by"], "confirmed_ms":int(proof["occurred_at"]*1000)}
        rows = self.con.execute(
            "SELECT * FROM messages WHERE trace_id=? AND dir='out' AND state='DELIVERED' "
            "AND ext_msg_id IS NOT NULL AND confirmed_by IS NOT NULL AND " + self._current_identity_sql() + " LIMIT 2", (trace_id,)
        ).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None
