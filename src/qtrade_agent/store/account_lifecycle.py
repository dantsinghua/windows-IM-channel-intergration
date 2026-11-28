from __future__ import annotations
import json
import sqlite3
from typing import Any, Optional

from .account_settings import AccountSettings
from .rows import first_row


class SeqExhausted(Exception):
    """某通道的账号序号 ``NN`` 用尽(00 §6:``NN=01–98``、**分配后永不复用**;99 留给安装自检,C-07)。

    这是**可预见的业务边界**,不是内部故障:一个通道累计建满 98 个号之后必然再也建不出来。
    因此不能让它以裸 ``ValueError`` 冒到 FastAPI 顶上变成 ``500 text/plain``(00 §10 的信封拿不到、
    ``INTERNAL`` 还会让调用方自动重试),由 API 层转 00 §8.3/§10 的 ``409 RESOURCE_EXHAUSTED``。
    """

    def __init__(self, channel: str, max_seq: int):
        super().__init__(f"{channel} 序号已用尽(seq>{max_seq})")
        self.channel = channel
        self.max_seq = max_seq


class AccountLifecycle(AccountSettings):

    def _next_seq(self, c: sqlite3.Connection, channel: str, now: int) -> int:
        """settings.seq.<channel> 单调递增(含已删除的不复用;05 §2.1.1 ②);在调用方的 BEGIN IMMEDIATE 里。"""
        r = c.execute("SELECT value_json FROM settings WHERE key=?", (f"seq.{channel}",)).fetchone()
        nxt = (int(json.loads(r[0])) if r else 0) + 1
        if nxt > 98:                                    # 99 保留给安装自检(C-07),seq ∈ 1..98
            raise SeqExhausted(channel, 98)
        self._write_setting(c, f'seq.{channel}', json.dumps(nxt), now, 'system:store')
        return nxt

    def create_account(self, *, channel: str, label: str, login_mode: str, quota_mb: int, remember: bool = False,
                       capture_text: Optional[bool] = None, identity: Optional[dict[str, Any]] = None, settings: Optional[dict[str, Any]] = None,
                       ports: Optional[dict[str, Any]] = None, container_name: Optional[str] = None, data_dir: Optional[str] = None,
                       mem_limit_mb: Optional[int] = None, now_ms: Optional[int] = None) -> dict[str, Any]:
        """#2:一个事务里分配 id(settings.seq.<channel> +1,永不复用)、落 accounts(state=created)与 account_runtime(desired_state=stopped,端口冗余)。"""
        now = now_ms or self._clock()
        host = "windows" if channel == "wechat" else "wsl"
        ports = ports or {}
        with self._tx() as c:
            seq = self._next_seq(c, channel, now)
            id = f"{self.ID_PREFIX[channel]}{seq:02d}"
            c.execute(
                "INSERT INTO accounts(id, channel, seq, label, host, state, login_mode, remember, quota_mb, capture_text, identity_json, settings_json, created_ms, updated_ms) "
                "VALUES (?,?,?,?,?,'created',?,?,?,?,?,?,?,?)",
                (id, channel, seq, label, host, login_mode, 1 if remember else 0, quota_mb, None if capture_text is None else int(capture_text),
                 json.dumps(identity or {}, ensure_ascii=False), json.dumps(settings or {}, ensure_ascii=False), now, now))
            c.execute(
                "INSERT INTO account_runtime(account_id, kind, desired_state, container_name, data_dir, adb_port, stream_port, frida_port, adb_serial, "
                "ws_port, http_port, webui_port, mem_limit_mb, updated_ms) VALUES (?,?,'stopped',?,?,?,?,?,?,?,?,?,?,?)",
                (id, self.RUNTIME_KIND[channel], container_name, data_dir, ports.get("adb"), ports.get("stream"), ports.get("frida"), ports.get("adb_serial"),
                 ports.get("ws"), ports.get("http"), ports.get("webui"), mem_limit_mb, now))
        return self.get_account_full(id)

    def transition(self, id: str, state: str, *, state_code: Optional[str] = None, state_reason: str = "", self_uid: Optional[str] = None,
                   enabled: Optional[bool] = None, desired_state: Optional[str] = None, deleted_ms: Optional[int] = None,
                   now_ms: Optional[int] = None) -> tuple[Optional[str], dict[str, Any]]:
        """账号状态迁移的唯一写点:改 accounts.state 与 account_runtime.error_since_ms 两个动作(02 §2.6 规范 SQL)在同一个 BEGIN IMMEDIATE 里。
        返回 (before_state, after_row)。"""
        if state not in self.STATES:
            raise ValueError(f"unknown state {state!r}")
        now = now_ms or self._clock()
        with self._tx() as c:
            r = c.execute("SELECT state, channel FROM accounts WHERE id=?", (id,)).fetchone()
            if r is None:
                raise KeyError(id)
            before = r["state"]
            c.execute("UPDATE accounts SET state=?, state_code=?, state_reason=?, self_uid=COALESCE(?, self_uid), updated_ms=? WHERE id=?",
                      (state, state_code, state_reason, self_uid, now, id))
            if enabled is not None:
                c.execute("UPDATE accounts SET enabled=? WHERE id=?", (1 if enabled else 0, id))
            if deleted_ms is not None:
                c.execute("UPDATE accounts SET deleted_ms=? WHERE id=?", (deleted_ms, id))
            if state == "running":
                c.execute("UPDATE accounts SET last_running_ms=?, last_seen_ms=? WHERE id=?", (now, now, id))
            c.execute("INSERT OR IGNORE INTO account_runtime(account_id, kind, updated_ms) VALUES (?,?,?)", (id, self.RUNTIME_KIND[r["channel"]], now))
            self._record_error_since(c, id, state, now)
            if desired_state is not None:
                c.execute("UPDATE account_runtime SET desired_state=?, updated_ms=? WHERE account_id=?", (desired_state, now, id))
            if state in ("stopped", "starting"):
                stamp = "last_stopped_ms" if state == "stopped" else "last_started_ms"
                c.execute(f"UPDATE account_runtime SET {stamp}=? WHERE account_id=?", (now, id))
        return before, self.get_account_full(id)

    def observe_qidian_identity(self, account_id: str, expected_uid: str, observed_uid: str,
                                *, now_ms: Optional[int] = None) -> Optional[dict[str, Any]]:
        """Commit a passively verified APK account change, never reuse old messages.

        The caller first closes the old receiver and invalidates its native guard.
        A compare-and-set prevents delayed observations from replacing a newer login.
        Native Android databases and unrelated account slots are never modified.
        """
        if (not isinstance(observed_uid, str) or not observed_uid.isascii()
                or not observed_uid.isdigit() or not 5 <= len(observed_uid) <= 20
                or observed_uid == expected_uid):
            return None
        now = self._clock() if now_ms is None else now_ms
        with self._tx() as db:
            row = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
            if (row is None or row['channel'] != 'qidian' or row['self_uid'] != expected_uid
                    or row['deleted_ms'] or not row['enabled'] or row['state'] not in ('running','degraded')):
                return None
            identity = self.native_identity(account_id)
            boundary = db.execute("SELECT COALESCE(MAX(seq),0) FROM events_outbox WHERE target='ws'").fetchone()[0]
            current = {"epoch": identity.get("epoch", 0) + 1, "uid": observed_uid,
                       "previous_uid": expected_uid, "outbox_seq": boundary, "changed_ms": now}
            self._write_setting(db, 'relay.identity.' + account_id, json.dumps(current), now, 'native-identity')
            db.execute("UPDATE accounts SET self_uid=?,self_nick=NULL,identity_json=?,"
                       "login_mode='manual',remember=0,credential_ref=NULL,settings_json='{}',"
                       "updated_ms=?,last_seen_ms=? WHERE id=?",
                       (observed_uid,json.dumps({'login_account':observed_uid}),now,now,account_id))
            self._insert_audit(db, kind="system", transport="system", actor="system:institution_collector",
                               action="account.native_identity_changed", account_id=account_id,
                               trace_id=None, result_code="OK",
                               detail={"old_uid": expected_uid, "new_uid": observed_uid,
                                       "identity_epoch": current["epoch"], "account_id": account_id}, now=now)
        return self.get_account_full(account_id)

    def native_identity(self, account_id: str) -> dict[str, Any]:
        return self.settings_get("relay.identity." + account_id) or {}

    def _identity_epoch(self, account_id: str) -> int:
        return self.native_identity(account_id).get("epoch", 0)

    @staticmethod
    def _current_identity_sql(table="messages") -> str:
        return (table + ".identity_epoch=COALESCE((SELECT json_extract(value_json,'$.epoch') "
                "FROM settings WHERE key='relay.identity.'||" + table + ".account_id),0)")

    def patch_account(self, id: str, *, now_ms: Optional[int] = None, **cols: Any) -> dict[str, Any]:
        bad = [k for k in cols if k not in self.ACCOUNT_PATCHABLE]
        if bad:
            raise ValueError(f"not patchable: {bad}")
        now = now_ms or self._clock()
        with self._tx() as c:
            for k, v in cols.items():
                c.execute(f"UPDATE accounts SET {k}=?, updated_ms=? WHERE id=?", (int(v) if isinstance(v, bool) else v, now, id))
        return self.get_account_full(id)

    def set_desired_state(self, id: str, desired: str, *, now_ms: Optional[int] = None) -> None:
        with self._tx() as c:
            c.execute("UPDATE account_runtime SET desired_state=?, updated_ms=? WHERE account_id=?", (desired, now_ms or self._clock(), id))

    def get_runtime(self, id: str) -> Optional[dict[str, Any]]:
        return first_row(self.con.execute("SELECT * FROM account_runtime WHERE account_id=?", (id,)))

    def list_recover_candidates(self) -> list[dict[str, Any]]:
        """02 §2.6:enabled=1 AND auto_recover=1 AND deleted_ms IS NULL AND account_runtime.desired_state='running',按 seq 升序。"""
        rows = self.con.execute("SELECT a.* FROM accounts a JOIN account_runtime r ON r.account_id=a.id "
                                "WHERE a.enabled=1 AND a.auto_recover=1 AND a.deleted_ms IS NULL AND r.desired_state='running' ORDER BY a.channel, a.seq").fetchall()
        return [dict(r) for r in rows]

    def ensure_pools(self, *, quota: dict[str, int], wsl_total_mb: int, wsl_reserved_mb: int, windows_total_mb: int, windows_reserved_mb: int,
                     now_ms: Optional[int] = None) -> None:
        """resource_pools 两行初始值(agent.toml [pool] 只是首次建表默认,C-43);已存在则不动。"""
        now = now_ms or self._clock()
        q = json.dumps({"qidian": int(quota["qidian"]), "qq": int(quota["qq"]), "wechat": int(quota["wechat"])})
        with self._tx() as c:
            c.execute("INSERT OR IGNORE INTO resource_pools(pool, total_mb, reserved_mb, quota_json, updated_ms) VALUES ('wsl', ?, ?, ?, ?)",
                      (wsl_total_mb, wsl_reserved_mb, q, now))
            c.execute("INSERT OR IGNORE INTO resource_pools(pool, total_mb, reserved_mb, quota_json, updated_ms) VALUES ('windows', ?, ?, ?, ?)",
                      (windows_total_mb, windows_reserved_mb, q, now))

    def pool_get(self, pool: str) -> Optional[dict[str, Any]]:
        r = self.con.execute("SELECT * FROM resource_pools WHERE pool=?", (pool,)).fetchone()
        return dict(r) | {"quota": json.loads(r["quota_json"])} if r else None

    def pool_set(self, pool: str, *, now_ms: Optional[int] = None, **cols: Any) -> None:
        now = now_ms or self._clock()
        with self._tx() as c:
            for k, v in cols.items():
                value = int(v) if isinstance(v, bool) else v
                c.execute(f"UPDATE resource_pools SET {k}=?, updated_ms=? WHERE pool=?", (value, now, pool))

    def pool_claim_wsl(self, quota_mb: int, *, now_ms: Optional[int] = None) -> bool:
        """行级 claim(R-08 §2.3.1 ③):条件 UPDATE + rowcount 判定,防两个并发新增同时通过预检;不用内存锁。"""
        with self._tx() as c:
            return c.execute(f"UPDATE resource_pools SET updated_ms=? WHERE pool='wsl' AND total_mb - reserved_mb - ({self.POOL_USED_SQL}) >= ?",
                            (now_ms or self._clock(), quota_mb)).rowcount == 1

    _CLEAR_PENDING = "slot_pending='', slot_pending_expires_ms=NULL, slot_pending_login_session_id=''"

    def _slot_update(self, assignment, condition, now_ms, *, values=(), expected=()):
        with self._tx() as c:
            return c.execute(f"UPDATE resource_pools SET {assignment}, updated_ms=? WHERE {condition}",
                             (*values, now_ms or self._clock(), *expected)).rowcount

    def wechat_slot_claim(self, target: str, login_session_id: str, expires_ms: int, *, now_ms: Optional[int] = None) -> bool:
        """02 §2.2.5:置 pending 的规范 UPDATE(三列同一条语句),rowcount==1 判抢到。"""
        return self._slot_update("slot_pending=?, slot_pending_expires_ms=?, slot_pending_login_session_id=?",
                                 "pool='windows' AND slot_holder='' AND slot_pending=''", now_ms,
                                 values=(target, expires_ms, login_session_id)) == 1

    def wechat_slot_release_pending(self, target: Optional[str] = None, *, now_ms: Optional[int] = None) -> int:
        if target is None:
            return self._slot_update(self._CLEAR_PENDING, "pool='windows' AND slot_pending<>''", now_ms)
        return self._slot_update(self._CLEAR_PENDING, "slot_pending=?", now_ms, expected=(target,))

    def wechat_slot_release_holder(self, holder: str, *, now_ms: Optional[int] = None) -> int:
        return self._slot_update("slot_holder=''", "pool='windows' AND slot_holder=?", now_ms, expected=(holder,))

    def wechat_slot_promote(self, target: str, *, now_ms: Optional[int] = None) -> bool:
        """02 §2.2.5「成功才把 ``pending`` 转 ``holder``」—— 规格原句是**一条** UPDATE,rowcount==1 判成功。

        单条语句同时置 ``slot_holder`` 并清三列,天然绕开 ``resource_pools`` 第二条 CHECK(「没有 pending 就不该有
        过期时刻/残留尝试 id」)对多条 UPDATE 的写入顺序要求。"""
        return self._slot_update("slot_holder=slot_pending, " + self._CLEAR_PENDING,
                                 "pool='windows' AND slot_holder='' AND slot_pending=?", now_ms, expected=(target,)) == 1

    def wechat_slot_renew_pending(self, target: str, expires_ms: int, *, now_ms: Optional[int] = None) -> bool:
        """T-11(`.omc/handoffs/wechat-channel.md`):登录流在世期间续期 ``slot_pending_expires_ms``,
        免得 ``[wechat] slot_pending_ttl_s``(600)先于 ``[accounts] qr_max_wait_s``(1800)到点被 reaper 误杀。"""
        with self._tx() as c:
            return c.execute("UPDATE resource_pools SET slot_pending_expires_ms=?, updated_ms=? "
                            "WHERE pool='windows' AND slot_pending=?", (int(expires_ms), now_ms or self._clock(), target)).rowcount == 1

    def wechat_merge_account(self, temp_id: str, old_id: str, wxid: str, *,
                             create_template: Optional[dict[str, Any]] = None, now_ms: Optional[int] = None) -> None:
        """05 §2.4.2.1 第 3 步 b) / 回滚表末行的合并事务。

        ⚠️ 语句顺序被两条库约束夹住:① ``ux_accounts_wxid`` 是「未软删且未合并」的部分唯一索引 ⇒ **必须先软删临时行**
        才能把同一 ``wxid`` 落到老行;② ``merged_into REFERENCES accounts(id)`` ⇒ **老行必须先存在**。
        故顺序 = 软删临时行 → 重建老行(如缺)→ 写墓碑指针 → 回填老行 → 槽位改指。"""
        now = now_ms or self._clock()
        with self._tx() as c:
            c.execute("UPDATE accounts SET deleted_ms=?, state='stopped', updated_ms=? WHERE id=?", (now, now, temp_id))
            if create_template is not None:
                c.execute("INSERT INTO accounts(id, channel, seq, label, host, state, login_mode, remember, quota_mb, wxid, self_uid, "
                          "identity_json, settings_json, created_ms, updated_ms) "
                          "VALUES (?,'wechat',?,?,'windows','created','qrcode',0,?,?,?,'{}','{}',?,?)",
                          (old_id, int(old_id[2:]), create_template["label"], create_template["quota_mb"], wxid, wxid, now, now))
                c.execute("INSERT OR IGNORE INTO account_runtime(account_id, kind, desired_state, updated_ms) VALUES (?,?,'stopped',?)",
                          (old_id, self.RUNTIME_KIND["wechat"], now))
            c.execute("UPDATE accounts SET merged_into=?, updated_ms=? WHERE id=?", (old_id, now, temp_id))
            c.execute("UPDATE accounts SET wxid=COALESCE(wxid, ?), self_uid=COALESCE(self_uid, ?), updated_ms=? WHERE id=?",
                      (wxid, wxid, now, old_id))
            c.execute("UPDATE resource_pools SET slot_pending=?, updated_ms=? WHERE pool='windows' AND slot_pending=?", (old_id, now, temp_id))

    def pool_calibration_note(self, *, run_id: str, account_id: str, channel: str, quota_mb: Optional[int],
                              evidence: dict[str, Any], actor: str = "token:console", now_ms: Optional[int] = None) -> None:
        """#25 单账号自校准的落点:把这一轮的建议与证据并进 ``resource_pools.calibration_json`` 的 ``per_account`` 子对象。

        **不改 `quota_json`** —— 单账号量出来的只是建议(下调还要过 `quota_auto_lower`),写回整池配额是 #71 的事。
        """
        now = now_ms or self._clock()
        with self._tx() as c:
            r = c.execute("SELECT calibration_json FROM resource_pools WHERE pool='wsl'").fetchone()
            blob = json.loads(r[0]) if r and r[0] else {}
            per = dict(blob.get("per_account") or {})
            per[account_id] = {"run_id": run_id, "channel": channel, "quota_mb": quota_mb,
                               "evidence": evidence, "calibrated_ms": now}
            blob["per_account"] = per
            c.execute("UPDATE resource_pools SET calibration_json=?, updated_ms=? WHERE pool='wsl'",
                      (json.dumps(blob, ensure_ascii=False), now))
        self.insert_audit(kind="api", transport="http", actor=actor, action="resources.calibrate", account_id=account_id,
                          result_code="OK", detail={"run_id": run_id, "scope": "account", "quota_mb": quota_mb}, now_ms=now)
