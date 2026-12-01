from __future__ import annotations
import json
from typing import Any, Optional

from ..events import iso8601
from ..store.transactions import write_count
from ..store.queries import _matching
from ..store.rows import first_row, all_rows as _rows
from .codes import DONE, NEVER_DELETE, RECEIPT_SENT, TERMINAL, CONFIRM_EXPIRED, CONFIRM_REQUIRED

_IN_TERMINAL = ",".join("?" * len(TERMINAL))
_IN_NEVER = ",".join("?" * len(NEVER_DELETE))
_TERMINAL_ARGS = tuple(sorted(TERMINAL))
_NEVER_ARGS = tuple(sorted(NEVER_DELETE))


class InboxRows:

    # ================================================================ mail_inbox
    def inbox_insert(self, **cols: Any) -> int:
        """插一行 ``mail_inbox``;返回 ``id``。列名逐字照 06 §3.1 / 02 DDL。"""
        cols.setdefault("received_ms", self._now())
        cols.setdefault("template", "none")
        cols.setdefault("status", "RECEIVED")
        cols.setdefault("to_addrs", "")
        cols.setdefault("folder", "")
        attach = cols.pop("attachments", None)
        if attach is not None:
            cols["attach_json"] = json.dumps(attach, ensure_ascii=False)
            cols["attach_cnt"] = len(attach)
        return self._insert_row("mail_inbox", self._known("mail_inbox", cols))

    def inbox_update(self, inbox_id: int, **cols: Any) -> None:
        self._update_row("mail_inbox", inbox_id, cols)

    def inbox_receipt_sent(self, inbox_id: int, dedup_key: str) -> None:
        # A confirmation notice is independent of the approved command's result.
        write_count(self._store,
                    "UPDATE mail_inbox SET status=? WHERE id=? AND status=?"
                    " AND (confirm_expires_ms IS NULL OR ?=?)",
                    (RECEIPT_SENT, inbox_id, DONE, dedup_key, f"receipt:{inbox_id}:result"))

    def inbox_get(self, inbox_id: int) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT * FROM mail_inbox WHERE id=?", (inbox_id,)))

    def inbox_by_uid(self, mailbox: str, folder: str, uidvalidity: Optional[int], uid: int) -> Optional[dict[str, Any]]:
        """§2.5 第 1 层:``(mailbox, folder, uidvalidity, uid)`` 唯一——崩溃窗口内同一封再拉到直接跳过。"""
        return first_row(self.con.execute(
            "SELECT * FROM mail_inbox WHERE mailbox=? AND folder=? AND uidvalidity IS ? AND uid=?",
            (mailbox, folder, uidvalidity, uid)))

    def inbox_by_uidl(self, mailbox: str, uidl: str) -> Optional[dict[str, Any]]:
        """§2.5 第 1 层(POP3):``(mailbox, uidl)`` 唯一。"""
        return first_row(self.con.execute("SELECT * FROM mail_inbox WHERE mailbox=? AND uidl=?", (mailbox, uidl)))

    def inbox_by_message_id(self, rfc_message_id: str) -> Optional[dict[str, Any]]:
        """§2.5 第 2 层:``rfc_message_id`` 唯一(缺失时存 ``sha256-…``)。"""
        return first_row(self.con.execute("SELECT * FROM mail_inbox WHERE rfc_message_id=?", (rfc_message_id,)))

    def inbox_by_body_sha(self, body_sha256: str) -> Optional[dict[str, Any]]:
        """§2.5 第 3 层:同内容不同 ``Message-ID`` 的重投落 ``DUPLICATE``。"""
        return first_row(self.con.execute("SELECT * FROM mail_inbox WHERE body_sha256=? ORDER BY id LIMIT 1",
                             (body_sha256,)))

    def inbox_by_req(self, *, req_id: str, from_addr: str, exclude_id: int,
                     status: Optional[str] = None) -> Optional[dict[str, Any]]:
        """§2.5 第 4 层的定位:同一发件人的同 ``req_id``(等价于同 ``mail:{短名}:{req_id}`` 幂等键)。

        ⚠️ 不用 ``idempotency_key`` 列定位:06 §3.1 提了这一列,02 v1 DDL(``schema_agent.sql``)里**还没建**
        (handoff「建议裁决 ⑤」);``(req_id, from_addr)`` 与改写后的键一一对应,不依赖那一列。
        """
        sql = "SELECT * FROM mail_inbox WHERE req_id=? AND from_addr=? AND id<>?"
        args: list[Any] = [req_id, from_addr, exclude_id]
        sql += _matching(args, status=status)
        return first_row(self.con.execute(sql + " ORDER BY id LIMIT 1", tuple(args)))

    def inbox_nonce_seen(self, from_addr: str, nonce: str) -> Optional[dict[str, Any]]:
        """§2.3.4 防重放:``(from_addr, nonce)`` 唯一索引;同发件人 24h 内重复 → ``DUPLICATE_NONCE``。"""
        return first_row(self.con.execute("SELECT * FROM mail_inbox WHERE from_addr=? AND nonce=? ORDER BY id LIMIT 1",
                             (from_addr, nonce)))

    def inbox_purge_nonces(self, older_than_ms: int) -> int:
        """§2.3.4:``nonce`` 保留 ``nonce_ttl_h = 24`` 后可清(只清 nonce 列,不动行)。"""
        return write_count(self._store, "UPDATE mail_inbox SET nonce=NULL WHERE nonce IS NOT NULL AND received_ms < ?",
                        (older_than_ms,))

    def inbox_fail_bump(self, inbox_id: int) -> int:
        """§5「毒邮件」:``fail_count`` 落库(进程重启不归零,照 ibquote ``etl_imap_state``)。"""
        with self._store._tx() as c:
            c.execute("UPDATE mail_inbox SET fail_count = fail_count + 1 WHERE id=?", (inbox_id,))
            r = c.execute("SELECT fail_count FROM mail_inbox WHERE id=?", (inbox_id,)).fetchone()
            return int(r["fail_count"]) if r else 0

    # ---------------------------------------------------------------- 高危待确认(§2.3.6 / §3.2 #68b~#68d)
    def pending_confirms(self, *, now_ms: Optional[int] = None) -> list[dict[str, Any]]:
        """🔴 R6-7:``GET /mail/pending-confirms`` 出参恰八键 ``{id, op, from_addr, account_id, args_digest, created_at, expires_at, remaining_ttl_s}``。

        **不含 ``confirm_via``/``confirm_nonce``**(v1 无此两列)。``remaining_ttl_s`` 由服务端算好。

        🔴 这就是 #68b 的**出参视图**(`confirms.list()` 与端点共用这一份,验收 M87 钉的也是它):
        02 #68b 逐字「`created_at` = `received_ms` **序列化**;`expires_at` = `confirm_expires_ms` **序列化**」,
        序列化口径 = 00 §6「时间(API/事件/**邮件**)一律 ISO 8601 带偏移」⇒ 两键出 ISO 字符串(此前是毫秒整数,
        键名 `*_at`、值 `*_ms`)。`id` 出**字符串**,与 #58/#59 的同一个 `mail_inbox.id` 同型(第四批 D-3)。
        `confirm_expires_ms` 与状态同一事务写(R6-7),正常不为空;万一为空回 ``null`` 且 `remaining_ttl_s=0`,不回 1970 年。
        """
        now = now_ms or self._now()
        rows = _rows(self.con.execute(
            "SELECT id, op, from_addr, account_id, args_digest, received_ms, confirm_expires_ms"
            "  FROM mail_inbox WHERE status=? ORDER BY confirm_expires_ms", (CONFIRM_REQUIRED,)))
        out = []
        for r in rows:
            exp = r["confirm_expires_ms"]
            out.append({
                "id": str(r["id"]), "op": r["op"], "from_addr": r["from_addr"], "account_id": r["account_id"],
                "args_digest": r["args_digest"],
                "created_at": iso8601(r["received_ms"]) if r["received_ms"] is not None else None,
                "expires_at": iso8601(exp) if exp is not None else None,
                "remaining_ttl_s": max(0, (exp - now) // 1000) if exp is not None else 0,
            })
        return out

    def confirm_claim(self, inbox_id: int, *, new_status: str, reason: Optional[str], now_ms: int) -> bool:
        """🔴 R6-20 原子 claim(两册同句):``rowcount==1`` 才继续,否则 ``409 CONFIRM_EXPIRED``。

        ``new_status`` 逐字 = approve→``ACCEPTED``、reject→``OP_DENIED``(并置 ``reason`` 前缀 ``REJECTED:``,R6-34)。
        """
        return write_count(self._store,
            "UPDATE mail_inbox SET status=?, reason=COALESCE(?, reason)"
            " WHERE id=? AND status=? AND confirm_expires_ms > ?",
            (new_status, reason, inbox_id, CONFIRM_REQUIRED, now_ms)) == 1

    def confirm_expire_one(self, inbox_id: int, *, now_ms: int) -> bool:
        """R6-20:``rowcount==0`` 且该行仍 ``CONFIRM_REQUIRED`` 而时刻已过 ⇒ 端点**顺手**置 ``CONFIRM_EXPIRED``,不等 reaper。"""
        return write_count(self._store,
            "UPDATE mail_inbox SET status=?, reason=?"
            " WHERE id=? AND status=? AND confirm_expires_ms IS NOT NULL AND confirm_expires_ms <= ?",
            (CONFIRM_EXPIRED, "CONFIRM_EXPIRED:待确认超过 danger_confirm_ttl_s 未在控制台处理",
             inbox_id, CONFIRM_REQUIRED, now_ms)) == 1

    def confirm_reaper(self, *, now_ms: int) -> list[dict[str, Any]]:
        """02 §3.1 的规范 SQL(``mail_confirm_reaper``,每 60 s;**只是兜底清扫,安全性不依赖其节拍**)。

        返回被过期掉的行(供调用方逐行记 ``mail.pending_confirm.expired`` 审计,``expired_by='reaper'``)。
        """
        with self._store._tx() as c:
            victims = _rows(c.execute(
                "SELECT id, op, from_addr, account_id, confirm_expires_ms FROM mail_inbox"
                " WHERE status=? AND confirm_expires_ms IS NOT NULL AND confirm_expires_ms <= ?",
                (CONFIRM_REQUIRED, now_ms)))
            if victims:
                c.execute(
                    "UPDATE mail_inbox SET status=?, reason=?"
                    " WHERE status=? AND confirm_expires_ms IS NOT NULL AND confirm_expires_ms <= ?",
                    (CONFIRM_EXPIRED, "CONFIRM_EXPIRED:待确认超过 danger_confirm_ttl_s 未在控制台处理",
                     CONFIRM_REQUIRED, now_ms))
            return victims

    # ---------------------------------------------------------------- 清理候选(§2.6;五处 NEVER_DELETE 门之三)
    def inbox_eligible(self, *, mailbox: str, retention_ms: int, now_ms: int, archive_required: bool,
                       limit: int) -> list[dict[str, Any]]:
        """§2.6.1 ``eligible(row)`` 逐字:终态 ∧ ``status ∉ NEVER_DELETE`` ∧ 归档已完成(若要求)∧ 过保留期。

        「``DONE`` 但回执还在队列里」由调用方另查 ``outbox_has_pending_receipt`` 排除(§2.6.1 末)。
        """
        sql = (f"SELECT * FROM mail_inbox WHERE mailbox=? AND deleted_ms IS NULL"
               f"   AND status IN ({_IN_TERMINAL}) AND status NOT IN ({_IN_NEVER})"
               f"   AND (? - received_ms) >= ?")
        args: list[Any] = [mailbox, *_TERMINAL_ARGS, *_NEVER_ARGS, now_ms, retention_ms]
        if archive_required:
            sql += " AND archived_ms IS NOT NULL"
        sql += " ORDER BY received_ms LIMIT ?"
        args.append(limit)
        return _rows(self.con.execute(sql, tuple(args)))

    def inbox_terminal_oldest(self, *, mailbox: str, limit: int) -> list[dict[str, Any]]:
        """§2.6.3 ②/③ 的候选选择循环:``where status ∈ TERMINAL and status ∉ NEVER_DELETE order by received_ms asc``。"""
        sql = (f"SELECT * FROM mail_inbox WHERE mailbox=? AND deleted_ms IS NULL"
               f"   AND status IN ({_IN_TERMINAL}) AND status NOT IN ({_IN_NEVER})"
               f" ORDER BY received_ms ASC LIMIT ?")
        return _rows(self.con.execute(sql, (mailbox, *_TERMINAL_ARGS, *_NEVER_ARGS, limit)))

    def inbox_terminal_outside(self, *, mailbox: str, dest: str) -> list[dict[str, Any]]:
        """§2.6.5 IMAP 第 1 步的候选:已进入终态、**还没搬进 ``processed_folder``** 的行。

        同样过 ``NEVER_DELETE`` 门(🔴 R6-1 门 ④:那两类连第一步的 MOVE/COPY 都不做,留原夹原位)。
        """
        sql = (f"SELECT * FROM mail_inbox WHERE mailbox=? AND deleted_ms IS NULL AND uid IS NOT NULL"
               f"   AND folder <> ? AND status IN ({_IN_TERMINAL}) AND status NOT IN ({_IN_NEVER})"
               f" ORDER BY id")
        return _rows(self.con.execute(sql, (mailbox, dest, *_TERMINAL_ARGS, *_NEVER_ARGS)))

    def inbox_kept_count(self, *, mailbox: str) -> int:
        """§2.6.3 ③ 的分母:``count(where status ∉ NEVER_DELETE and deleted_ms is null)``——🔴 R6-26:分母也不含这两类。"""
        r = self.con.execute(
            f"SELECT COUNT(*) AS n FROM mail_inbox WHERE mailbox=? AND deleted_ms IS NULL AND status NOT IN ({_IN_NEVER})",
            (mailbox, *_NEVER_ARGS)).fetchone()
        return int(r["n"])

    def inbox_size_sum(self, *, mailbox: str) -> int:
        """§2.6.4「IMAP 无 QUOTA」:``Σ RFC822.SIZE``(本系统范围内、未删邮件)。"""
        r = self.con.execute(
            "SELECT COALESCE(SUM(size_bytes),0) AS s FROM mail_inbox WHERE mailbox=? AND deleted_ms IS NULL",
            (mailbox,)).fetchone()
        return int(r["s"])

    def inbox_mark_deleted(self, inbox_id: int, *, now_ms: int, reason: Optional[str] = None) -> None:
        cols: dict[str, Any] = {"deleted_ms": now_ms}
        if reason:
            cols["reason"] = reason
        self.inbox_update(inbox_id, **cols)
