from __future__ import annotations
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

from . import store as schema
from ..bus.qidian_claim import PREFIX as QIDIAN_CLAIM
from ..ids import message_id
from ..models import REPLY_STORE_KEYS, Message, unparsed_reply
from ..text import norm
from .queries import _matching
from .rows import insert_record, all_rows, first_row
from .transactions import write_sql

MESSAGE_TEXT_REDACTED_PREFIX = "privacy.redacted.message."
NATIVE_MESSAGE_REDACTED_PREFIX = "privacy.redacted.native."


@dataclass(frozen=True)
class IngestResult:
    inserted: bool
    changed: bool
    id: str


def compute_fingerprint(account_id: str, session_id: str, sender: Optional[str], text: Optional[str],
                        media_sha256s: list[str], ts_ms: int) -> str:
    """06 §2.9.2:``sha256(account_id | session_id | sender_id_or_name | norm(text) | media_sha256s | ts 取整到秒)``。"""
    raw = "|".join([account_id, session_id, sender or "", norm(text), ",".join(sorted(media_sha256s)), str(ts_ms // 1000)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class MessageMerging:

    _QQ_FAMILY_SCOPE = ("account_id=? AND identity_epoch=COALESCE("
                        "(SELECT json_extract(value_json,'$.epoch') FROM settings WHERE key=?),0)")
    _QQ_FAMILY_ROWIDS = (f"SELECT rowid FROM messages WHERE {_QQ_FAMILY_SCOPE} AND ext_msg_id=? UNION ALL "
                        f"SELECT rowid FROM messages WHERE {_QQ_FAMILY_SCOPE} AND ext_msg_id>=? AND ext_msg_id<?")

    @staticmethod
    def _qq_family_args(account_id: str, ext: str) -> tuple[str, ...]:
        scope = (account_id, "relay.identity." + account_id)
        return (*scope, ext, *scope, ext + "#", ext + "$")

    def latest_qq_family(self, account_id: str, ext: str, *, connection=None):
        c = self.con if connection is None else connection
        return c.execute(f"SELECT * FROM messages WHERE rowid IN ({self._QQ_FAMILY_ROWIDS}) "
                         "ORDER BY ts_ms DESC, rowid DESC LIMIT 1", self._qq_family_args(account_id, ext)).fetchone()

    def message_text_redacted(self, message_id: str, *, connection=None) -> bool:
        c = self.con if connection is None else connection
        return c.execute("SELECT 1 FROM settings WHERE key=?",
                         (MESSAGE_TEXT_REDACTED_PREFIX + message_id,)).fetchone() is not None

    def _ingest_one(self, c: sqlite3.Connection, msg: Message, now: int) -> IngestResult:
        self._verify_native_uid(c, msg.account_id, getattr(msg, '_native_account_uid', None))
        if msg.ext_msg_id is not None:
            ext = msg.ext_msg_id.split("#", 1)[0] if msg.channel == "qq" else msg.ext_msg_id
            prior = c.execute("SELECT json_extract(value_json,'$') FROM settings WHERE "
                              "key=? || json_array(?,?,?,?)", (NATIVE_MESSAGE_REDACTED_PREFIX, msg.account_id,
                              self._identity_epoch(msg.account_id), ext, msg.ts_ms if msg.channel == "qq" else None)).fetchone()
            if prior is not None:
                return IngestResult(False, False, prior[0])
        self._upsert_session(c, msg, now)

        # ① bus 出向先落库(C-21/R6-16):幂等重试命中同 idempotency_key 直接复用这一行
        if msg.dir == "out" and msg.state == "SENDING" and msg.ext_msg_id is None:
            if msg.idempotency_key:
                r = c.execute("SELECT id FROM messages WHERE account_id=? AND idempotency_key=? AND dir='out' AND " + self._current_identity_sql(),
                              (msg.account_id, msg.idempotency_key)).fetchone()
                if r:
                    msg.id = r["id"]
                    return IngestResult(False, False, r["id"])
            return IngestResult(True, False, self._insert_message(c, msg, now))

        assert msg.ext_msg_id is not None, "入向/读回行必须带 ext_msg_id(anchor 路用 fingerprint 作 ext)"

        # ② 去重键:先查再插(99c C-03)
        if msg.channel == "qq":
            # QQ message_id 复用(06 §2.9.2 / R6-51):与同键族(原行 + 已有 #n 行)里 **ts 最大的那一行** 比;|ts 差| > 1h 判新、后缀 = 族行数 + 1
            existing = self.latest_qq_family(msg.account_id, msg.ext_msg_id, connection=c)
        else:
            existing = c.execute("SELECT id, ts_ms, revoked, text, reply_json FROM messages WHERE account_id=? AND ext_msg_id=? AND " + self._current_identity_sql(),
                                 (msg.account_id, msg.ext_msg_id)).fetchone()
        if existing is not None:
            if msg.channel == "qq" and abs(msg.ts_ms - existing["ts_ms"]) > schema.QQ_ID_REUSE_MS:
                n = c.execute(f"SELECT COUNT(*) FROM ({self._QQ_FAMILY_ROWIDS})",
                              self._qq_family_args(msg.account_id, msg.ext_msg_id)).fetchone()[0]
                return IngestResult(True, False, self._insert_message(c, msg, now, ext_override=f"{msg.ext_msg_id}#{n + 1}"))
            changed = bool(msg.revoked and not existing["revoked"])
            capture_changed = changed
            if changed:
                c.execute("UPDATE messages SET revoked=1, revoked_ms=COALESCE(?, revoked_ms, ?), revoked_by=COALESCE(?, revoked_by) WHERE id=?",
                          (msg.revoked_ms, now, msg.revoked_by, existing["id"]))
            if (existing["text"] is None and msg.text is not None
                    and not self.message_text_redacted(existing["id"], connection=c)
                    and self.capture_text_for(msg.account_id, msg.session_id)):
                c.execute("UPDATE messages SET text=?, text_len=? WHERE id=?", (msg.text, len(msg.text), existing["id"]))
                capture_changed = True
            if capture_changed:
                self._append_capture_source(c, existing["id"], now)
            msg.id = existing["id"]
            msg.reply = self._stored_reply(existing["reply_json"])     # 已存在的行不改 reply_json;事件与库同形
            return IngestResult(False, changed, existing["id"])

        # ③ 入向轮询撞到自己发的(06 §2.12):只对我方出向的读回行
        if msg.self and msg.dir == "out" and msg.channel != "wechat":
            cand = self._find_merge_candidate(c, msg)
            if cand is not None:
                c.execute("UPDATE messages SET ext_msg_id=?, state='DELIVERED', confirmed_by=?, confirmed_ms=? WHERE id=?",
                          (msg.ext_msg_id, self._confirmed_by_for(msg.source), now, cand["id"]))
                reply = self._reply_for_ingest(c, msg)
                if reply is not None:       # 既有行 reply_json 为 NULL 才补写;补写本身不算 changed
                    c.execute("UPDATE messages SET reply_json=? WHERE id=? AND reply_json IS NULL",
                              (json.dumps(reply, ensure_ascii=False), cand["id"]))
                msg.reply = self._stored_reply(c.execute("SELECT reply_json FROM messages WHERE id=?", (cand["id"],)).fetchone()[0])
                msg.id = cand["id"]
                msg.received_ms = now
                return IngestResult(False, True, cand["id"])

        # ④ 真新行(含「非本系统发出的我方消息」:dir=out、trace_id NULL、state=DELIVERED)
        mid = self._insert_message(c, msg, now)
        if msg.channel == "qidian" and msg.dir == "out" and msg.self:
            epoch = self._identity_epoch(msg.account_id)
            self._reconcile_qidian_taps(c, msg.account_id, msg.session_id, epoch)
            self._update_qidian_placeholders(c, msg.account_id, epoch, msg.ext_msg_id)
        return IngestResult(True, False, mid)

    # ------------------------------------------------------------------ 出向行状态
    def message_state(self, id: str) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT id, state, ext_msg_id, confirmed_by, confirmed_ms, trace_id FROM messages WHERE id=?", (id,)))

    def mark_out_state(self, id: str, state: str) -> None:
        assert state in ("UNCONFIRMED", "FAILED")
        write_sql(self, "UPDATE messages SET state=? WHERE id=? AND dir='out' AND state='SENDING'", (state, id))

    def find_out_by_text(self, account_id: str, session_id: str, text: str, window_ms: int, ts_ms: int) -> Optional[dict[str, Any]]:
        """confirm_probe 用:同会话、同 norm(text)、窗内的已确认出向行。"""
        rows = self.con.execute(
            "SELECT id, text, ts_ms, ext_msg_id, state FROM messages WHERE account_id=? AND session_id=? AND dir='out' AND ext_msg_id IS NOT NULL AND ABS(ts_ms-?) <= ? AND " + self._current_identity_sql(),
            (account_id, session_id, ts_ms, window_ms)).fetchall()
        n = norm(text)
        return next((dict(r) for r in rows if n and norm(r["text"]) == n), None)

    def get_message(self, id: str) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT * FROM messages WHERE id=? AND " + self._current_identity_sql(), (id,)))

    def complete_native_media(self, message_id: str, *, account_id: str, expected_uid: str,
                              expected_epoch: int, expected_ext: str, media: list[dict[str, Any]],
                              expected_media_json: str = "[]") -> bool:
        """Fill one verified native image's empty attachment list without changing its history."""
        if (not isinstance(expected_uid, str) or not expected_uid
                or type(expected_epoch) is not int or expected_epoch < 0
                or not isinstance(expected_ext, str) or not expected_ext
                or not isinstance(expected_media_json, str)
                or not isinstance(media, list) or not 1 <= len(media) <= 20
                or any(not isinstance(item, dict) or item.get("kind") != "image"
                       or not isinstance(item.get("wa_path"), str)
                       or not item["wa_path"].startswith("/wa/v1/wechat/media/")
                       or "media_id" in item for item in media)):
            raise ValueError("native_media_completion_invalid")
        encoded = json.dumps(media, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > 65536:
            raise ValueError("native_media_completion_invalid")
        with self._tx() as connection:
            account = connection.execute(
                "SELECT channel,self_uid,enabled,deleted_ms,state FROM accounts WHERE id=?", (account_id,)).fetchone()
            if (account is None or account["channel"] != "wechat" or account["self_uid"] != expected_uid
                    or not account["enabled"] or account["deleted_ms"] is not None
                    or account["state"] not in ("running", "degraded")
                    or self._identity_epoch(account_id) != expected_epoch):
                raise ValueError("native_media_identity_changed")
            row = connection.execute(
                "SELECT account_id,channel,type,source,ext_msg_id,identity_epoch,media_json FROM messages WHERE id=?",
                (message_id,)).fetchone()
            if (row is None or row["account_id"] != account_id or row["channel"] != "wechat"
                    or row["type"] != "image" or row["source"] != "chatlog"
                    or row["ext_msg_id"] != expected_ext or row["identity_epoch"] != expected_epoch):
                raise ValueError("native_media_message_changed")
            try:
                existing = json.loads(row["media_json"])
                expected = json.loads(expected_media_json)
            except (TypeError, ValueError) as error:
                raise ValueError("native_media_revision_invalid") from error
            if existing == media:
                return False
            if existing != [] or expected != [] or row["media_json"] != expected_media_json:
                raise ValueError("native_media_revision_conflict")
            changed = connection.execute("UPDATE messages SET media_json=? WHERE id=? AND media_json=?",
                                         (encoded, message_id, expected_media_json))
            if changed.rowcount != 1:
                raise ValueError("native_media_revision_conflict")
            self._append_capture_source(connection, message_id, self._clock(), historical=True)
            return True

    def list_messages(self, account_id: str, *, session_id: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT * FROM messages WHERE account_id=? AND " + self._current_identity_sql()
        params: list[Any] = [account_id]
        sql += _matching(params, session_id=session_id)
        sql += " ORDER BY ts_ms DESC, id DESC LIMIT ?"
        params.append(limit)
        return all_rows(self.con.execute(sql, params))

    def count_messages(self, account_id: str) -> int:
        return self.con.execute("SELECT COUNT(*) FROM messages WHERE account_id=? AND " + self._current_identity_sql(), (account_id,)).fetchone()[0]

    @staticmethod
    def _message_fingerprint(msg, text):
        media_shas = [m["sha256"] for m in msg.media if m.get("sha256")]
        return compute_fingerprint(msg.account_id, msg.session_id, msg.sender_id or msg.sender_name, text, media_shas, msg.ts_ms)

    def _row_values(self, msg: Message, now: int) -> dict[str, Any]:
        text = msg.text
        fp = self._message_fingerprint(msg, text)
        msg.fingerprint = fp
        msg.received_ms = now
        stored_text = text if self.capture_text_for(msg.account_id, msg.session_id) else None
        return {
            "identity_epoch": self._identity_epoch(msg.account_id), "id": msg.id or message_id(now), "ext_msg_id": msg.ext_msg_id, "dedup_kind": msg.dedup_kind, "fingerprint": fp,
            "account_id": msg.account_id, "channel": msg.channel, "session_id": msg.session_id,
            "dir": msg.dir, "type": msg.type, "state": msg.state if msg.dir == "out" else "DELIVERED",
            "text": stored_text, "text_len": len(text) if text is not None else None,
            "text_hash": hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None,
            "media_json": json.dumps(msg.media, ensure_ascii=False), "sender_id": msg.sender_id, "sender_name": msg.sender_name,
            "is_self": 1 if msg.self else 0, "ts_ms": msg.ts_ms, "received_ms": now, "source": msg.source,
            "revoked": 1 if msg.revoked else 0, "revoked_ms": msg.revoked_ms, "revoked_by": msg.revoked_by,
            "trace_id": msg.trace_id, "idempotency_key": msg.idempotency_key, "raw_ref": msg.raw_ref,
        }

    def _reply_for_ingest(self, c: sqlite3.Connection, msg: Message) -> Optional[dict[str, Any]]:
        """02 §2.8.1「`reply` 的写入时机」:入库这一刻的存储形;``resolved_message_id`` 只在这里确定性关联一次。

        同账号 + 同会话 + 同 ``identity_epoch`` 内 ``ext_msg_id = source_ext_msg_id`` 恰 1 行才填,否则 null(禁止启发式)。
        QQ/微信本轮恒无引用。
        """
        reply = msg.reply
        if msg.channel != "qidian" or not isinstance(reply, dict):
            return None
        if reply.get("state") != "ok":
            return unparsed_reply()
        out = {k: reply.get(k) for k in REPLY_STORE_KEYS}
        out["resolved_message_id"] = None
        if not self.capture_text_for(msg.account_id, msg.session_id):
            out["text"] = None
        src = out.get("source_ext_msg_id")
        if isinstance(src, str) and src:
            rows = c.execute("SELECT id FROM messages WHERE account_id=? AND session_id=? AND identity_epoch=? AND ext_msg_id=? LIMIT 2",
                             (msg.account_id, msg.session_id, self._identity_epoch(msg.account_id), src)).fetchall()
            if len(rows) == 1:
                out["resolved_message_id"] = rows[0]["id"]
        else:
            out["source_ext_msg_id"] = None
        return out

    @staticmethod
    def _stored_reply(reply_json: Optional[str]) -> Optional[dict[str, Any]]:
        if not reply_json:
            return None
        try:
            v = json.loads(reply_json)
        except ValueError:
            return None
        return v if isinstance(v, dict) else None

    def _insert_message(self, c: sqlite3.Connection, msg: Message, now: int, *, ext_override: Optional[str] = None) -> str:
        v = self._row_values(msg, now)
        if ext_override is not None:
            v["ext_msg_id"] = ext_override
        reply = self._reply_for_ingest(c, msg)
        v["reply_json"] = json.dumps(reply, ensure_ascii=False) if reply is not None else None
        msg.reply = reply
        insert_record(c, "messages", v)
        c.execute("UPDATE sessions SET msg_count = msg_count + 1 WHERE id = ?", (msg.session_id,))
        self._append_capture_source(c, v["id"], now)
        msg.id = v["id"]
        return v["id"]

    def _find_merge_candidate(self, c: sqlite3.Connection, msg: Message) -> Optional[sqlite3.Row]:
        """06 §2.12「入向轮询撞到自己发的」:只对 self=True 的出向读回行;返回定序后的那一行或 None。"""
        if msg.channel == "qidian" and self.qidian_event_origin(
                c, msg.account_id, msg.session_id, self._identity_epoch(msg.account_id), msg.ext_msg_id):
            # Preserve the independent native row, including its actual timestamp.
            # A neighbouring ordinary placeholder cannot claim it either.
            return None
        rows = c.execute(
            "SELECT id, rowid AS rid, session_id, ts_ms, text, fingerprint FROM messages "
            "WHERE account_id=? AND dir='out' AND state IN ('SENDING','UNCONFIRMED') AND ext_msg_id IS NULL AND "
            "NOT EXISTS(SELECT 1 FROM commands t WHERE t.trace_id=messages.trace_id AND t.origin_actor GLOB ?) AND "
            + self._current_identity_sql(), (msg.account_id, QIDIAN_CLAIM + "*")).fetchall()
        my_fp = self._message_fingerprint(msg, msg.text)
        my_norm = norm(msg.text)
        # 空文本守卫(R6-44):两侧任一为空时不走这一支,只认 fingerprint
        matches = (row for row in rows if row["fingerprint"] == my_fp or (
            row["session_id"] == msg.session_id and my_norm and norm(row["text"]) == my_norm
            and abs(msg.ts_ms - row["ts_ms"]) <= self.out_merge_window_ms))
        # |time − ts| 最小,并列取更早写入
        return min(matches, key=lambda row: (abs(msg.ts_ms - row["ts_ms"]), row["rid"]), default=None)

    @staticmethod
    def _confirmed_by_for(source: str) -> str:
        return {"qidian_db": "ingest_merge", "chatlog": "chatlog", "onebot": "get_msg"}.get(source, "ingest_merge")

    def _verify_native_uid(self, db, account_id, expected_uid):
        if expected_uid is None:
            return
        row = db.execute("SELECT self_uid FROM accounts WHERE id=?", (account_id,)).fetchone()
        if row is None or row[0] != expected_uid:
            raise ValueError("native_identity_changed_before_ingest")
