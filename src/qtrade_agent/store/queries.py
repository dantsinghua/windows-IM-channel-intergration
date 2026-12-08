from __future__ import annotations

from .rows import all_rows, first_row
from typing import Any, Optional


def _matching(params, prefix="", **fields):
    matches = [(name, value) for name, value in fields.items() if value]
    params.extend(value for _, value in matches)
    return "".join(f" AND {prefix}{name}=?" for name, _ in matches)


def _window(params, stamp, since, until):
    terms = [(op, value) for op, value in ((">=", since), ("<=", until)) if value is not None]
    params.extend(value for _, value in terms)
    return "".join(f" AND {stamp} {op} ?" for op, _ in terms)


def _before(params, stamp, key, cursor, *, key_type=str):
    if cursor is None:
        return ""
    params.extend((int(cursor[0]), int(cursor[0]), key_type(cursor[1])))
    return f" AND ({stamp} < ? OR ({stamp} = ? AND {key} < ?))"


_MESSAGE_SELECT = (
    "SELECT m.*, s.name AS session_name, s.kind AS session_kind, s.native_id AS session_native_id, "
    "a.self_nick AS account_self_nick, a.label AS account_label "
    "FROM messages m JOIN sessions s ON s.id = m.session_id "
    "LEFT JOIN accounts a ON a.id = m.account_id"
)


class StoreQueries:

    def _message_scope(self, allowed_accounts):
        where = [self._current_identity_sql("m")]
        params = list(allowed_accounts or [])
        if allowed_accounts is not None:
            where.append("m.account_id IN (" + ",".join("?" for _ in params) + ")" if params else "0")
        return where, params

    def message_stats(self, *, allowed_accounts: Optional[list[str]] = None) -> dict[str, int]:
        """Count retained message rows in the same scope as the message centre."""
        where, params = self._message_scope(allowed_accounts)
        total, received = self.con.execute(
            "SELECT COUNT(*), COUNT(CASE WHEN m.dir='in' THEN 1 END) "
            "FROM messages m JOIN sessions s ON s.id=m.session_id WHERE " + " AND ".join(where), params,
        ).fetchone()
        return {"total": total, "received": received, "sent": total - received}

    def query_messages(self, *, account_id: Optional[str] = None, session_id: Optional[str] = None, dir: Optional[str] = None,
                       type: Optional[str] = None, state: Optional[str] = None, since_ms: Optional[int] = None, until_ms: Optional[int] = None,
                       sender: Optional[str] = None, q: Optional[str] = None, limit: int = 100,
                       before: Optional[tuple[int, str]] = None, allowed_accounts: Optional[list[str]] = None) -> tuple[list[dict[str, Any]], bool]:
        """#48:``q`` ≥ 3 字走 FTS trigram(多词 AND),否则 LIKE(``slow_match=True``);按 ts_ms DESC, id DESC;``before`` = 上一页末行 (ts_ms, id)。"""
        sql = _MESSAGE_SELECT
        if allowed_accounts is not None and not allowed_accounts:
            return [], False
        where, params = self._message_scope(allowed_accounts)
        words = (q or "").split()
        fts_words = [w for w in words if len(w) >= 3]          # trigram:≥3 字符子串才能命中
        like_words = [w for w in words if len(w) < 3]          # 2 字回退 LIKE(02 §2.8.6);多词一律 AND
        slow = bool(like_words)
        if fts_words:
            sql += " JOIN messages_fts f ON f.rowid = m.rowid"
            params.append(" AND ".join('"' + w.replace('"', '""') + '"' for w in fts_words))
            where.append("f.messages_fts MATCH ?")
        for w in like_words:
            where.append("m.text LIKE ?"); params.append(f"%{w}%")
        filters = _matching(params, "m.", account_id=account_id, session_id=session_id, dir=dir, type=type, state=state)
        filters += _window(params, "m.ts_ms", since_ms, until_ms)
        if sender:
            filters += " AND (m.sender_id=? OR m.sender_name=?)"; params += [sender, sender]
        if before is not None:
            filters += " AND (m.ts_ms < ? OR (m.ts_ms = ? AND m.id < ?))"; params += [before[0], before[0], before[1]]
        sql += " WHERE " + " AND ".join(where) + filters
        sql += " ORDER BY m.ts_ms DESC, m.id DESC LIMIT ?"
        params.append(limit)
        return all_rows(self.con.execute(sql, params)), slow

    def get_message_full(self, id: str) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute(
            _MESSAGE_SELECT + " WHERE m.id=? AND " + self._current_identity_sql("m"),
            (id,),
        ))

    def get_command(self, trace_id: str) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT * FROM commands WHERE trace_id=? AND " + self._current_identity_sql("commands"), (trace_id,)))

    def list_commands(self, account_id: str, *, status: Optional[str] = None, op: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        sql, params = "SELECT c.*, r.ok, r.code, r.data_json, r.cost_ms, r.source, r.confirmed_by, r.error_message, r.error_retryable, r.error_needs_human, r.finished_ms AS result_finished_ms FROM commands c " \
                      "LEFT JOIN command_results r ON r.trace_id = c.trace_id WHERE c.account_id=?", [account_id]
        sql += " AND " + self._current_identity_sql("c")
        sql += _matching(params, "c.", status=status, op=op)
        sql += " ORDER BY c.submitted_ms DESC LIMIT ?"
        params.append(limit)
        return all_rows(self.con.execute(sql, params))

    # ------------------------------------------------------------------ api 用的查询(账号 / 会话 / 消息 / 指令 / 调用方)
    def list_accounts(self, *, channel: Optional[str] = None, state: Optional[str] = None, enabled: Optional[bool] = None,
                      include_deleted: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT a.*, r.app_version AS runtime_app_version, r.kind AS runtime_kind, r.container_name, r.adb_port, r.stream_port, r.frida_port, " \
              "r.adb_serial, r.ws_port, r.http_port, r.webui_port, r.wechat_version, r.wxkey_dll, r.error_since_ms AS runtime_error_since_ms, " \
              "r.desired_state, r.data_dir, r.mem_limit_mb, r.container_id, r.last_started_ms, r.last_stopped_ms, r.last_boot_completed_ms, " \
              "r.container_mem_anon_mb " \
              "FROM accounts a LEFT JOIN account_runtime r ON r.account_id = a.id WHERE 1=1"
        params: list[Any] = []
        if not include_deleted:
            sql += " AND a.deleted_ms IS NULL"
        sql += _matching(params, "a.", channel=channel, state=state)
        if enabled is not None:
            sql += " AND a.enabled=?"; params.append(1 if enabled else 0)
        sql += " ORDER BY a.channel, a.seq"
        return all_rows(self.con.execute(sql, params))

    def get_account_full(self, id: str) -> Optional[dict[str, Any]]:
        rows = [row for row in self.list_accounts(include_deleted=True) if row["id"] == id]
        return rows[0] if rows else None

    def upsert_runtime(self, account_id: str, *, kind: str, app_version: Optional[str] = None, now_ms: Optional[int] = None, **cols: Any) -> None:
        """account_runtime 行(runtime 模块是 owner;本期给测试与 app_version 回填用)。"""
        now = now_ms or self._clock()
        with self._tx() as c:
            c.execute("INSERT INTO account_runtime(account_id, kind, app_version, updated_ms) VALUES (?,?,?,?) "
                      "ON CONFLICT(account_id) DO UPDATE SET kind=excluded.kind, app_version=COALESCE(excluded.app_version, account_runtime.app_version), updated_ms=excluded.updated_ms",
                      (account_id, kind, app_version, now))
            for k, v in cols.items():
                c.execute(f"UPDATE account_runtime SET {k}=? WHERE account_id=?", (v, account_id))

    def list_sessions(self, *, account_id: Optional[str] = None, keyword: Optional[str] = None, kind: Optional[str] = None,
                      limit: Optional[int] = 100) -> list[dict[str, Any]]:
        return self._sessions_query(account_id, keyword, kind, limit, paged=False)

    # ------------------------------------------------------------------ C-42 统一分页(02 §3.4 通用段;游标 G-16)
    #: 🔴 **只新增、不改既有 `list_accounts` / `list_sessions` 的签名与行为**(那两个的调用方遍布 runtime/scheduler)。
    #: 排序列必须与游标里的 `ts_ms` 同一列,否则翻页期间插入新行会重复 / 漏行(G-16 的「不用 OFFSET」就是为这个)。

    def list_accounts_page(self, *, channel: Optional[str] = None, state: Optional[str] = None, enabled: Optional[bool] = None,
                           include_deleted: bool = False, since_ms: Optional[int] = None, until_ms: Optional[int] = None,
                           limit: int = 100, before: Optional[tuple[int, str]] = None) -> list[dict[str, Any]]:
        """#1 的分页视图:按 ``(created_ms, id)`` 降序,``before`` = 上一页末行。

        账号表行数以「本机能跑几个容器」为上限(两位数),故复用 :meth:`list_accounts` 的过滤后在内存里排序切片 ——
        过滤条件只有一处、不会与列表端点走样。
        """
        rows = self.list_accounts(channel=channel, state=state, enabled=enabled, include_deleted=include_deleted)
        rows.sort(key=lambda r: (int(r["created_ms"] or 0), str(r["id"])), reverse=True)
        if since_ms is not None:
            rows = [r for r in rows if int(r["created_ms"] or 0) >= since_ms]
        if until_ms is not None:
            rows = [r for r in rows if int(r["created_ms"] or 0) <= until_ms]
        if before is not None:
            bts, bid = int(before[0]), str(before[1])
            rows = [r for r in rows if (int(r["created_ms"] or 0), str(r["id"])) < (bts, bid)]
        return rows[:limit]

    def list_sessions_page(self, *, account_id: Optional[str] = None, keyword: Optional[str] = None, kind: Optional[str] = None,
                           since_ms: Optional[int] = None, until_ms: Optional[int] = None,
                           limit: int = 100, before: Optional[tuple[int, str]] = None, allowed_accounts: Optional[list[str]] = None) -> list[dict[str, Any]]:
        """#26 的分页视图:按 ``(COALESCE(last_msg_ms,0), id)`` 降序(与 ``ix_sessions_account_last`` 同向),``before`` = 上一页末行。"""
        return self._sessions_query(account_id, keyword, kind, limit, paged=True, allowed=allowed_accounts,
                                    since_ms=since_ms, until_ms=until_ms, before=before)

    def _sessions_query(self, account_id, keyword, kind, limit, *, paged, allowed=None, since_ms=None, until_ms=None, before=None):
        sql, params = "SELECT * FROM sessions WHERE " + self._current_identity_sql("sessions"), []
        if allowed is not None:
            if not allowed:
                return []
            sql += " AND account_id IN (" + ",".join("?" for _ in allowed) + ")"
            params.extend(allowed)
        sql += _matching(params, account_id=account_id, kind=kind)
        if keyword:
            sql += " AND (name LIKE ? OR native_id LIKE ?)"
            params.extend([f"%{keyword}%", f"%{keyword}%"])
        stamp = "COALESCE(last_msg_ms, 0)"
        sql += _window(params, stamp, since_ms, until_ms)
        sql += _before(params, stamp, "id", before)
        sql += f" ORDER BY {stamp} DESC, id" + (" DESC" if paged else "")
        if paged or limit is not None:
            sql += " LIMIT ?"
            params.append(limit if paged else int(limit))
        return all_rows(self.con.execute(sql, params))
