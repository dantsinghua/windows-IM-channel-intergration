"""邮件记录、待执行指令及邮件游标的读写 —— 规格:docs/06 §3.1(``mail_inbox``/``mail_outbox``/``mail_cleanup_log`` 列定案)、§2.9.3(``cursors`` 键)。

**薄封装**:复用 ``store.Store`` 的单写连接与 ``_tx_lock``(02 §2.2.8「唯一读写 ``agent.db`` 的地方」),
邮件 DDL 由 ``store/schema_agent.sql`` 和顺序迁移管理。

关键口径:
- 🔴 R6-20 原子 claim:``approve``/``reject`` 一条 ``UPDATE … WHERE id=:id AND status='CONFIRM_REQUIRED' AND confirm_expires_ms > :now_ms``,``rowcount==1`` 才继续。
- 🔴 R6-19:``confirm_expires_ms`` **一经写入即保留**,approve/reject/过期都不清。
- 🔴 R6-26:删 ``mail_inbox`` 行与把该行 ``uidl`` 写进 ``pop3_uidl_recent`` **必须同一事务**;LRU 挤出时 ``NEVER_DELETE`` 的 ``uidl`` 最后被挤。
"""
from __future__ import annotations
import asyncio
import json
import sqlite3
from typing import Any, Optional, Iterable

from ..store.queries import _before, _matching, _window
from ..store.rows import first_row, all_rows as _rows
from ..store.transactions import write_sql
from .codes import NEVER_DELETE
from .inbox_rows import _IN_TERMINAL, _IN_NEVER, _TERMINAL_ARGS, _NEVER_ARGS, InboxRows
from .outbox_rows import OutboxRows
from .pending_rows import PendingRows


def _page(repository, table, timestamp, *, status=None, kind=None, since_ms=None, until_ms=None, q=None, limit, before=None):
    args = []
    sql = f"SELECT * FROM {table} WHERE 1=1"
    sql += _matching(args, status=status, kind=kind)
    sql += _window(args, timestamp, since_ms, until_ms)
    if q:
        sql += " AND (subject LIKE ? OR from_addr LIKE ?)"
        args.extend([f"%{q}%", f"%{q}%"])
    sql += _before(args, timestamp, "id", before, key_type=int)
    sql += f" ORDER BY {timestamp} DESC, id DESC LIMIT ?"
    args.append(limit)
    return _rows(repository.con.execute(sql, tuple(args)))


POP3_UIDL_RECENT_MAX = 2000         # §2.9.3:``pop3_uidl_recent`` = 最近 2000 个 UIDL
CURSOR_IMAP_UID = "imap_uid:{folder}"       # §2.9.3:**每文件夹一条**(02 写的不带夹名,多夹时须带)
CURSOR_POP3_STAT = "pop3_stat"
CURSOR_POP3_UIDL_RECENT = "pop3_uidl_recent"
CURSOR_PROTOCOL_STATE = "protocol_state"    # §2.1.1:每个 mailbox_key 一份回落状态


class MailStore(InboxRows, OutboxRows, PendingRows):
    """邮件侧的 store 门面;所有写走 ``Store._tx()``(单写连接 + 事务整体互斥)。"""

    def __init__(self, store: Any):
        self._store = store
        # One Agent owns the database. Reloads share this repository and lock.
        self.dispatch_lock = asyncio.Lock()

    @property
    def con(self) -> sqlite3.Connection:
        return self._store.con

    def _now(self) -> int:
        return self._store._clock()

    def columns(self, table: str) -> set[str]:
        """库里真有的列。

        ⚠️ 06 §3.1 提的两列在 02 v1 DDL(= ``store/schema_agent.sql``)里**还没建**:
        ``mail_inbox.effective_protocol``(v0.3 E-1)与 ``mail_outbox.render_notes``(v0.3 E-4)。
        DDL 的 owner 是 02、``store/`` 包不归本批改,故写入时按本方法过滤未建的列(见 handoff「建议裁决 ⑤」)。
        """
        key = f"_cols_{table}"
        cached = getattr(self, key, None)
        if cached is None:
            cached = {str(r[1]) for r in self.con.execute(f"PRAGMA table_info({table})").fetchall()}
            setattr(self, key, cached)
        return cached

    def _known(self, table: str, cols: dict[str, Any]) -> dict[str, Any]:
        have = self.columns(table)
        return {k: v for k, v in cols.items() if k in have}

    def _insert_row(self, table, values):
        names = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        with self._store._tx() as connection:
            cursor = connection.execute(f"INSERT INTO {table}({names}) VALUES ({placeholders})", tuple(values.values()))
            return int(cursor.lastrowid)

    def _update_row(self, table, row_id, changes):
        values = self._known(table, changes)
        if values:
            assignments = ",".join(name + "=?" for name in values)
            with self._store._tx() as connection:
                connection.execute(f"UPDATE {table} SET {assignments} WHERE id=?", (*values.values(), row_id))

    # ================================================================ mail_routes
    def routes_list(self) -> list[dict[str, Any]]:
        return _rows(self.con.execute("SELECT * FROM mail_routes ORDER BY id"))

    def route_upsert(self, *, channel: Optional[str], account_id: Optional[str],
                     inbound_json: dict[str, Any], outbound_json: dict[str, Any],
                     enabled: bool = True, now_ms: Optional[int] = None) -> int:
        """按 ``(COALESCE(channel,''), COALESCE(account_id,''))`` 唯一键 upsert 一条路由(02 §3.1 ``ux_mail_routes_key``)。"""
        now = now_ms or self._now()
        with self._store._tx() as c:
            row = c.execute("SELECT id FROM mail_routes WHERE COALESCE(channel,'')=? AND COALESCE(account_id,'')=?",
                            (channel or "", account_id or "")).fetchone()
            payload = (json.dumps(inbound_json, ensure_ascii=False), json.dumps(outbound_json, ensure_ascii=False),
                       1 if enabled else 0, now)
            if row is not None:
                c.execute("UPDATE mail_routes SET inbound_json=?, outbound_json=?, enabled=?, updated_ms=? WHERE id=?",
                          payload + (row["id"],))
                return int(row["id"])
            cur = c.execute(
                "INSERT INTO mail_routes(channel, account_id, inbound_json, outbound_json, enabled, created_ms, updated_ms)"
                " VALUES (?,?,?,?,?,?,?)",
                (channel, account_id, payload[0], payload[1], payload[2], now, now))
            return int(cur.lastrowid)

    def route_find(self, *, channel: Optional[str], account_id: Optional[str]) -> Optional[dict[str, Any]]:
        """按 upsert 的同一把唯一键取一行(没有回 ``None``)。"""
        row = self.con.execute("SELECT * FROM mail_routes WHERE COALESCE(channel,'')=? AND COALESCE(account_id,'')=?",
                               (channel or "", account_id or "")).fetchone()
        return dict(row) if row is not None else None

    def route_delete(self, route_id: int) -> None:
        """只给「新建路由时 Vault 写失败」的补偿用:删掉刚占位插入的那一行(S-8,backend-sec-1)。"""
        write_sql(self._store, "DELETE FROM mail_routes WHERE id=?", (route_id,))

    def route_swap_json(self, route_id: int, *, old_inbound: Any, old_outbound: Any,
                        inbound_json: dict[str, Any], outbound_json: dict[str, Any]) -> bool:
        """比较并交换:库里两列仍是 ``old_*`` 原文才改写(存量明文迁移用,防与并发 PUT 互相覆盖);回是否改到。"""
        with self._store._tx() as c:
            cur = c.execute(
                "UPDATE mail_routes SET inbound_json=?, outbound_json=? WHERE id=? AND inbound_json IS ? AND outbound_json IS ?",
                (json.dumps(inbound_json, ensure_ascii=False), json.dumps(outbound_json, ensure_ascii=False),
                 route_id, old_inbound, old_outbound))
            return cur.rowcount == 1

    def inbox_archived_bytes(self, *, mailbox: str) -> int:
        """#56 ``cleanup.archived_mb`` 的源:该邮件账号已归档(``archived_path`` 仍在,§2.6.7 过期会置空)行的 ``size_bytes`` 之和。"""
        r = self.con.execute("SELECT COALESCE(SUM(size_bytes),0) FROM mail_inbox WHERE mailbox=? AND archived_path IS NOT NULL",
                             (mailbox,)).fetchone()
        return int(r[0] or 0)

    # ================================================================ mail_cleanup_log
    def cleanup_log_insert(self, **cols: Any) -> int:
        """§2.6.8:每轮一行;``detail_json`` 必带 ``skipped_oversize``/``skipped_out_of_scope``(R6-26 门生效的唯一可观测证据)。"""
        detail = cols.pop("detail", None)
        if detail is not None:
            cols["detail_json"] = json.dumps(detail, ensure_ascii=False)
        cols.setdefault("detail_json", "{}")
        return self._insert_row("mail_cleanup_log", cols)

    def cleanup_log_list(self, limit: int = 50) -> list[dict[str, Any]]:
        return _rows(self.con.execute("SELECT * FROM mail_cleanup_log ORDER BY started_ms DESC, id DESC LIMIT ?",
                                      (limit,)))

    def cleanup_log_last_round(self) -> Optional[dict[str, Any]]:
        """最近一轮**清理**(不含 ``archive_rotation``:归档滚动不量配额,那几列恒空)—— #56 ``inbound.quota`` 的源。"""
        return first_row(self.con.execute("SELECT * FROM mail_cleanup_log WHERE trigger != 'archive_rotation'"
                                      " ORDER BY started_ms DESC, id DESC LIMIT 1"))

    def inbox_list(self, *, status: Optional[str] = None, since_ms: Optional[int] = None,
                   until_ms: Optional[int] = None, q: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        """§2.7 收件时间线:``GET /mail/inbox?status&since&until&q&limit&cursor``(``q`` 只搜主题与发件人)。"""
        return _page(self, "mail_inbox", "received_ms", status=status, since_ms=since_ms, until_ms=until_ms, q=q, limit=limit)

    def outbox_list(self, *, status: Optional[str] = None, kind: Optional[str] = None,
                    limit: int = 100) -> list[dict[str, Any]]:
        return _page(self, "mail_outbox", "created_ms", status=status, kind=kind, limit=limit)

    def cleanup_log_list_page(self, *, since_ms: Optional[int] = None, until_ms: Optional[int] = None,
                              limit: int = 50, before: Optional[tuple[int, str]] = None) -> list[dict[str, Any]]:
        """#65 的分页视图:``(started_ms, id)`` 降序;``before`` = 上一页末行 ``(ts_ms, id)``(C-42 / G-16)。"""
        return _page(self, "mail_cleanup_log", "started_ms", since_ms=since_ms, until_ms=until_ms, limit=limit, before=before)

    # ------------------------------------------------------------------ C-42 统一分页(02 §3.4 通用段;游标 G-16)
    #: 🔴 只新增,不动既有 `inbox_list` / `outbox_list`(投递器与清理器还在按原签名调)。
    #: 排序列 = 游标里的 `ts_ms` 同一列(收件按 `received_ms`、出件按 `created_ms`),翻页期间进新邮件也不重不漏。

    def inbox_list_page(self, *, status: Optional[str] = None, since_ms: Optional[int] = None,
                        until_ms: Optional[int] = None, q: Optional[str] = None, limit: int = 100,
                        before: Optional[tuple[int, str]] = None) -> list[dict[str, Any]]:
        """#58 的分页视图:``(received_ms, id)`` 降序;``before`` = 上一页末行 ``(ts_ms, id)``。"""
        return _page(self, "mail_inbox", "received_ms", status=status, since_ms=since_ms, until_ms=until_ms,
                     q=q, limit=limit, before=before)

    def outbox_list_page(self, *, status: Optional[str] = None, kind: Optional[str] = None,
                         since_ms: Optional[int] = None, until_ms: Optional[int] = None, limit: int = 100,
                         before: Optional[tuple[int, str]] = None) -> list[dict[str, Any]]:
        """#61 的分页视图:``(created_ms, id)`` 降序;``before`` = 上一页末行 ``(ts_ms, id)``。"""
        return _page(self, "mail_outbox", "created_ms", status=status, kind=kind, since_ms=since_ms,
                     until_ms=until_ms, limit=limit, before=before)

    # ---------------------------------------------------------------- 行清理(§2.6.7 + 🔴 R6-26 两条硬约束)
    def purge_inbox_rows(self, *, owner: str, older_than_ms: int, now_ms: Optional[int] = None) -> int:
        """按 ``[retention] mail_inbox_rows_days`` 删本地行;**与把 ``uidl`` 写进 ``pop3_uidl_recent`` 同一事务**(R6-26 ①)。

        🔴 清的是本地 ``mail_inbox`` 行,**不是服务器上的邮件**(§2.6.7)。``NEVER_DELETE`` 两类的 ``uidl`` 标记为
        受保护,LRU 挤出时最后被挤(R6-26 ②)——它们的原信还在服务器上,被挤出就会复发登记与告警。
        """
        now = now_ms or self._now()
        with self._store._tx() as c:
            victims = _rows(c.execute(
                "SELECT id, uidl, status FROM mail_inbox WHERE received_ms < ? AND uidl IS NOT NULL", (older_than_ms,)))
            deleted = c.execute("DELETE FROM mail_inbox WHERE received_ms < ?", (older_than_ms,)).rowcount
            if victims:
                protected = [v["uidl"] for v in victims if v["status"] in NEVER_DELETE]
                plain = [v["uidl"] for v in victims if v["status"] not in NEVER_DELETE]
                self._uidl_remember(c, owner, plain=plain, protected=protected, now_ms=now)
            return deleted

    def _uidl_recent_raw(self, owner: str) -> tuple[list[str], int]:
        cur = self._store.cursor_get(owner, CURSOR_POP3_UIDL_RECENT)
        if cur is None or not cur.value:
            return [], 0
        try:
            arr = json.loads(cur.value)
        except ValueError:
            return [], 0
        return ([str(x) for x in arr] if isinstance(arr, list) else []), int(cur.value_int or 0)

    def _uidl_remember(self, c: sqlite3.Connection, owner: str, *, plain: Iterable[str],
                       protected: Iterable[str], now_ms: int) -> None:
        """写 ``pop3_uidl_recent``:数组**队首先被挤**,受保护的恒在队尾 ``value_int`` 个位置(R6-26 ②)。"""
        arr, prot_n = self._uidl_recent_raw(owner)
        head, tail = (arr[: len(arr) - prot_n], arr[len(arr) - prot_n:]) if prot_n else (arr, [])
        for u in plain:
            if u and u not in head and u not in tail:
                head.append(u)
        for u in protected:
            if not u:
                continue
            if u in head:
                head.remove(u)
            if u not in tail:
                tail.append(u)
        overflow = len(head) + len(tail) - POP3_UIDL_RECENT_MAX
        if overflow > 0:
            head = head[overflow:] if overflow <= len(head) else []    # 先挤普通(原信早已 DELE,挤掉无害)
        c.execute("INSERT INTO cursors(owner, kind, value, value_int, updated_ms) VALUES (?,?,?,?,?)"
                  " ON CONFLICT(owner, kind) DO UPDATE SET value=excluded.value, value_int=excluded.value_int,"
                  " updated_ms=excluded.updated_ms",
                  (owner, CURSOR_POP3_UIDL_RECENT, json.dumps(head + tail, ensure_ascii=False), len(tail), now_ms))

    def uidl_recent(self, owner: str) -> list[str]:
        """§2.9.3:快速过滤用;**真去重靠 ``mail_inbox(mailbox, uidl)`` 唯一索引**(UIDL 不单调,不能当水位)。"""
        arr, _ = self._uidl_recent_raw(owner)
        return arr

    def uidl_remember(self, owner: str, uidl: str, *, protected: bool = False, now_ms: Optional[int] = None) -> None:
        now = now_ms or self._now()
        with self._store._tx() as c:
            self._uidl_remember(c, owner, plain=[] if protected else [uidl],
                                protected=[uidl] if protected else [], now_ms=now)

    # ================================================================ cursors(§2.9.3 邮件五行)
    def imap_watermark(self, owner: str, folder: str) -> tuple[Optional[int], int]:
        """``imap_uid:<folder>``:``value = uidvalidity``、``value_int = last_uid``;每文件夹一条。"""
        cur = self._store.cursor_get(owner, CURSOR_IMAP_UID.format(folder=folder))
        if cur is None:
            return None, 0
        uv = int(cur.value) if (cur.value or "").isdigit() else None
        return uv, int(cur.value_int or 0)

    def imap_watermark_set(self, owner: str, folder: str, *, uidvalidity: Optional[int], last_uid: int) -> None:
        self._store.cursor_set(owner, CURSOR_IMAP_UID.format(folder=folder), last_uid,
                               str(uidvalidity) if uidvalidity is not None else None)

    def pop3_stat_set(self, owner: str, *, count: int, octets: int) -> None:
        self._store.cursor_set(owner, CURSOR_POP3_STAT, octets,
                               json.dumps({"count": count, "octets": octets}, ensure_ascii=False))

    def pop3_stat(self, owner: str) -> dict[str, Any]:
        cur = self._store.cursor_get(owner, CURSOR_POP3_STAT)
        return cur.value_json() if cur is not None else {}

    def protocol_state(self, owner: str) -> dict[str, Any]:
        """§2.1.1:每个 ``mailbox_key`` 一份回落状态(``cursors(owner=mail:<mailbox>, kind=protocol_state)``)。"""
        cur = self._store.cursor_get(owner, CURSOR_PROTOCOL_STATE)
        return cur.value_json() if cur is not None else {}

    def protocol_state_set(self, owner: str, state: dict[str, Any]) -> None:
        self._store.cursor_set(owner, CURSOR_PROTOCOL_STATE, None, json.dumps(state, ensure_ascii=False))
