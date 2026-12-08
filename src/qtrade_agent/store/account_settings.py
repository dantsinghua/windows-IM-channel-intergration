from __future__ import annotations
from .transactions import write_sql
import hashlib

from .rows import all_rows, first_row
import json
from typing import Any, Optional


class AccountSettings:

    # ------------------------------------------------------------------ 账号(最小;完整生命周期在 api/runtime)
    def ensure_account(self, id: str, channel: str, *, label: Optional[str] = None, state: str = "created",
                       login_mode: str = "password", quota_mb: Optional[int] = None, self_uid: Optional[str] = None) -> None:
        seq = int(id[2:])
        host = "windows" if channel == "wechat" else "wsl"
        now = self._clock()
        if quota_mb is None:
            quota_mb = {"qidian": 2560, "qq": 614, "wechat": 1536}[channel]     # 02 §7.1 [pool] quota_* 初始值
        with self._tx() as c:
            c.execute(
                "INSERT INTO accounts(id, channel, seq, label, host, state, login_mode, quota_mb, self_uid, created_ms, updated_ms) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state, self_uid=COALESCE(excluded.self_uid, accounts.self_uid), updated_ms=excluded.updated_ms",
                (id, channel, seq, label or id, host, state, login_mode, quota_mb, self_uid, now, now))

    def get_account(self, id: str) -> Optional[dict[str, Any]]:
        """accounts 行 + account_runtime.app_version(告警 evidence.app_version 的来源;02 §3.7)。"""
        return first_row(self.con.execute("SELECT a.*, r.app_version AS runtime_app_version FROM accounts a "
                             "LEFT JOIN account_runtime r ON r.account_id = a.id WHERE a.id=? AND a.deleted_ms IS NULL", (id,)))

    def set_account_state(self, id: str, state: str, *, state_code: Optional[str] = None,
                          self_uid: Optional[str] = None, state_reason: str = "") -> None:
        self.transition(id, state, state_code=state_code, state_reason=state_reason, self_uid=self_uid)

    def _seed(self) -> None:
        """settings.seq.* 三行(02 §3.1 注:account_id 永不复用的真值);幂等。"""
        now = self._clock()
        with self._tx() as c:
            for ch in ("qidian", "qq", "wechat"):
                c.execute("INSERT OR IGNORE INTO settings(key, value_json, updated_ms, updated_by) VALUES (?, '0', ?, 'system:store')", (f"seq.{ch}", now))

    def settings_get(self, key: str) -> Any:
        r = self.con.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else None

    def settings_list_prefix(self, prefix: str) -> list[dict[str, Any]]:
        """按键前缀列 ``settings`` 行(``{key, value, updated_ms, updated_by}``);按 ``key`` 升序。

        给「一组同前缀的键就是一张表」的那几处用(现用于 ``mail.hmac.<短名>`` = HMAC 发件人短名表)。
        """
        rows = self.con.execute("SELECT key, value_json, updated_ms, updated_by FROM settings WHERE key LIKE ? ORDER BY key",
                                (prefix.replace("%", "") + "%",)).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                value = json.loads(r["value_json"])
            except (ValueError, TypeError):
                value = None
            if value is None:                       # 吊销写的是 null(行留着),不算一条
                continue
            out.append({"key": r["key"], "value": value, "updated_ms": r["updated_ms"], "updated_by": r["updated_by"]})
        return out

    @staticmethod
    def _write_setting(db, key, encoded, now, actor):
        db.execute("INSERT INTO settings(key,value_json,updated_ms,updated_by) VALUES (?,?,?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
                   "updated_ms=excluded.updated_ms, updated_by=excluded.updated_by", (key, encoded, now, actor))

    def settings_set(self, key: str, value: Any, *, actor: str = "system", now_ms: Optional[int] = None) -> None:
        now = now_ms or self._clock()
        with self._tx() as c:
            self._write_setting(c, key, json.dumps(value, ensure_ascii=False), now, actor)

    def settings_swap(self, key: str, old_json: str, value: Any, *, actor: str = "system", now_ms: Optional[int] = None) -> bool:
        """比较并交换:库里 ``value_json`` 仍逐字等于 ``old_json`` 才改(存量密钥迁移用,防与并发 PUT 互覆)。"""
        now = now_ms or self._clock()
        with self._tx() as c:
            return c.execute("UPDATE settings SET value_json=?, updated_ms=?, updated_by=? WHERE key=? AND value_json=?",
                            (json.dumps(value, ensure_ascii=False), now, actor, key, old_json)).rowcount == 1

    @staticmethod
    def _recovery_budget(con, key, now_ms, maximum, cooldown_ms):
        if not key.startswith("recovery.") or type(maximum) is not int or not 0 <= maximum <= 1000:
            raise ValueError("Invalid recovery budget")
        row = con.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
        try:
            history = json.loads(row[0]) if row else []
            if not isinstance(history, list) or len(history) > 1000 or any(type(t) is not int or t < 0 for t in history):
                raise ValueError("Invalid history")
        except (ValueError, TypeError):
            return [], "recovery_budget_invalid"
        history = sorted(t for t in history if now_ms - t < 3_600_000)
        if len(history) >= maximum:
            return history, "recovery_budget_exhausted"
        if history and now_ms - history[-1] < cooldown_ms:
            return history, "recovery_cooldown"
        return history, ""

    def recovery_attempt_available(self, key: str, *, now_ms: int, maximum: int, cooldown_ms: int = 60_000) -> bool:
        _, reason = self._recovery_budget(self.con, key, now_ms, maximum, cooldown_ms)
        return not reason

    def reserve_recovery_attempt(self, key: str, *, now_ms: int, maximum: int, cooldown_ms: int = 60_000) -> dict:
        """Atomically reserve a disruptive attempt before performing any side effect.

        Failed attempts count. A process restart or healthy probe does not reset the
        rolling hour. Corrupt/future budget data never silently grants a new quota.
        """
        with self._tx() as con:
            history, reason = self._recovery_budget(con, key, now_ms, maximum, cooldown_ms)
            if reason:
                return {"allowed": False, "reason": reason, "attempts": len(history)}
            history.append(now_ms)
            self._write_setting(con, key, json.dumps(history), now_ms, 'system:recovery')
            return {"allowed": True, "reason": "", "attempts": len(history)}

    def api_client_by_token(self, token: str) -> Optional[dict[str, Any]]:
        h = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return first_row(self.con.execute("SELECT * FROM api_clients WHERE auth_kind='bearer' AND secret_hash=? AND enabled=1 AND revoked_ms IS NULL", (h,)))

    def upsert_api_client(self, *, app_id: str, name: str, level: str, token: str, allow_accounts: Optional[list[str]] = None,
                          ip_allow: Optional[list[str]] = None, now_ms: Optional[int] = None) -> None:
        now = now_ms or self._clock()
        with self._tx() as c:
            c.execute("INSERT INTO api_clients(app_id, name, auth_kind, secret_hash, level, ip_allow_json, allow_accounts_json, created_ms, updated_ms) "
                      "VALUES (?,?,'bearer',?,?,?,?,?,?) ON CONFLICT(app_id) DO UPDATE SET secret_hash=excluded.secret_hash, level=excluded.level, "
                      "allow_accounts_json=excluded.allow_accounts_json, ip_allow_json=excluded.ip_allow_json, updated_ms=excluded.updated_ms, revoked_ms=NULL, enabled=1",
                      (app_id, name, hashlib.sha256(token.encode("utf-8")).hexdigest(), level,
                       json.dumps(ip_allow or []), json.dumps(allow_accounts or ["*"]), now, now))

    def api_client_touch(self, app_id: str, now_ms: int) -> None:
        write_sql(self, "UPDATE api_clients SET last_used_ms=? WHERE app_id=?", (now_ms, app_id))

    # ------------------------------------------------------------------ #90~#93 api_clients 管理(02 §3.4.6)
    # 🔴 本段是 API 层 #90~#93 的最小支撑,**只新增方法、不改上面任何既有函数**(含 `api_client_by_token`)。
    def api_clients_list(self, *, include_revoked: bool = False) -> list[dict[str, Any]]:
        """#90 列表(**不含 secret**:`secret_hash` 一并不出表,由 API 层再过一道也无妨)。"""
        sql = "SELECT * FROM api_clients" + ("" if include_revoked else " WHERE revoked_ms IS NULL") + " ORDER BY created_ms, app_id"
        return all_rows(self.con.execute(sql))

    def api_client_get(self, app_id: str) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT * FROM api_clients WHERE app_id=?", (app_id,)))

    def api_client_create(self, *, app_id: str, name: str, auth_kind: str, level: str, token: str,
                          ip_allow: Optional[list[str]] = None, allow_ops: Optional[list[str]] = None,
                          allow_accounts: Optional[list[str]] = None, rate_per_min: int = 120,
                          api_version_min: int = 1, secret_ref: Optional[str] = None,
                          now_ms: Optional[int] = None) -> dict[str, Any]:
        """#91 新建:``token`` 只在此一次传输,库里只落 ``sha256``。``app_id`` 已存在 ⇒ 抛 ``sqlite3.IntegrityError``。"""
        now = now_ms or self._clock()
        with self._tx() as c:
            c.execute("INSERT INTO api_clients(app_id, name, auth_kind, secret_hash, secret_ref, level, ip_allow_json, allow_ops_json, "
                      "allow_accounts_json, rate_per_min, api_version_min, enabled, created_ms, updated_ms) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                      (app_id, name, auth_kind, hashlib.sha256(token.encode("utf-8")).hexdigest(), secret_ref, level,
                       json.dumps(ip_allow or [], ensure_ascii=False), json.dumps(allow_ops or ["*"], ensure_ascii=False),
                       json.dumps(allow_accounts or ["*"], ensure_ascii=False), int(rate_per_min), int(api_version_min), now, now))
        return self.api_client_get(app_id) or {}

    def api_client_rotate(self, app_id: str, token: str, *, now_ms: Optional[int] = None) -> Optional[str]:
        """#92 轮换:换 ``secret_hash``,回**旧 hash**(宽限期由 API 层落 ``settings`` 登记,库里不留旧值)。"""
        now = now_ms or self._clock()
        row = self.api_client_get(app_id)
        if row is None:
            return None
        with self._tx() as c:
            c.execute("UPDATE api_clients SET secret_hash=?, updated_ms=?, revoked_ms=NULL, enabled=1 WHERE app_id=?",
                      (hashlib.sha256(token.encode("utf-8")).hexdigest(), now, app_id))
        return str(row["secret_hash"])

    def api_client_revoke(self, app_id: str, *, now_ms: Optional[int] = None) -> bool:
        """#93 吊销:``enabled=0`` + ``revoked_ms``(行保留,审计要能回指)。"""
        now = now_ms or self._clock()
        return write_sql(self, "UPDATE api_clients SET enabled=0, revoked_ms=?, updated_ms=? WHERE app_id=? AND revoked_ms IS NULL",
                        (now, now, app_id)).rowcount > 0

    def api_client_by_hash(self, secret_hash: str) -> Optional[dict[str, Any]]:
        """按 ``sha256(token)`` 取行(#92 宽限期复核用;**不判 enabled/revoked**,判定留给调用方)。"""
        return first_row(self.con.execute("SELECT * FROM api_clients WHERE auth_kind='bearer' AND secret_hash=?", (secret_hash,)))
