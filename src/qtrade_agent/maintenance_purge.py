from __future__ import annotations
from contextlib import closing
from typing import Any, Optional


class RetentionCleanup:
    def enforce_critical(self) -> CleanupReport:
        """§2.8.8:命中 ``DISK_FULL`` 立即按 ``critical`` 动作走一遍(置开关 + 清理 + 递减保留期)。"""
        self.level = maintenance.LEVEL_CRITICAL
        self.actions = maintenance.ACTIONS_CRITICAL
        return self._cleanup_and_shrink()

    # ------------------------------------------------------------ 水位巡检(health 每轮调)
    def check_watermark(self, *, now_ms: Optional[int] = None) -> dict[str, Any]:
        """§2.8.8:读余量 → 定级 → 置开关 → 告警 → high/critical 即时清理(+ critical 递减保留期)。"""
        now = now_ms if now_ms is not None else self._clock()
        free = self.free_mb()
        level = self.disk_level(free)
        prev = self.level
        self.level = level
        self.actions = {maintenance.LEVEL_NORMAL: (), maintenance.LEVEL_WARN: (), maintenance.LEVEL_HIGH: maintenance.ACTIONS_HIGH, maintenance.LEVEL_CRITICAL: maintenance.ACTIONS_CRITICAL}[level]
        if level == maintenance.LEVEL_NORMAL:
            self.retention_shrunk_to = None      # 余量恢复后 retention 不自动回弹的是**已改的配置**,本字段只是展示位
            if self._alerts is not None and prev != maintenance.LEVEL_NORMAL:
                self._alerts.resolve(maintenance.H12_DISK_LOW, subject=self.disk_subject)
        elif self._alerts is not None:
            # warn 只告警;high 起升 crit(§3.7 H12 行)——同键级别翻转会再发一次 firing(00 §7.5 / R6-56 ⑦)
            self._alerts.firing(maintenance.H12_DISK_LOW, subject=self.disk_subject,
                                severity="warn" if level == maintenance.LEVEL_WARN else "crit",
                                evidence=self.sizes() | {"level": level}, hint_actions=["open_env", "run_cleanup"])
        report = None
        if level in (maintenance.LEVEL_HIGH, maintenance.LEVEL_CRITICAL):
            report = self._cleanup_and_shrink(now_ms=now)
        snap = self.watermark_snapshot()
        if report is not None:
            snap["cleanup"] = {"freed_mb": report.freed_mb, "deleted": report.deleted}
        return snap

    def _cleanup_and_shrink(self, *, now_ms: Optional[int] = None) -> CleanupReport:
        """即时清理一轮;``critical`` 且仍不达标 → 30→14→7 递减重清(每档记审计 + alert),到 7 天仍不达标 → ``DB_WRITE_FAILED``。"""
        now = now_ms if now_ms is not None else self._clock()
        report = self.cleanup_once(now_ms=now)
        if self.level != maintenance.LEVEL_CRITICAL:
            return report
        target = self.cfg.disk_high_mb           # §2.8.8:逐步清理到剩余 ≥ disk_high_mb 即达标
        for days in maintenance.RETENTION_SHRINK_STEPS:
            if self.free_mb() >= target:
                return report
            cap = self._store.retention_critical_cap
            if cap is not None and days >= cap:
                continue
            self._store.retention_critical_cap = days
            self.retention_days_effective = min(self.cfg.messages_days, days)
            self.retention_shrunk_to = days
            self._store.insert_audit(kind="system", transport="local", actor="system:maintenance",
                                     action="retention.shrink", detail={"retention_days": days} | self.sizes(), now_ms=now)
            if self._alerts is not None:
                self._alerts.firing(maintenance.H12_DISK_LOW, subject=self.disk_subject, severity="crit",
                                    evidence=self.sizes() | {"retention_shrunk_to": days},
                                    hint_actions=["open_env", "run_cleanup"])
            step = self.cleanup_once(now_ms=now, retention_days=days)
            report.freed_mb += step.freed_mb
            report.files_removed += step.files_removed
            for k, v in step.deleted.items():
                report.bump(k, v)
        if self.free_mb() < target and self._alerts is not None:
            self._alerts.firing(maintenance.DB_WRITE_FAILED, subject=self.disk_subject, severity="crit",
                                evidence=self.sizes() | {"retention_days": maintenance.RETENTION_SHRINK_STEPS[-1]},
                                hint_actions=["open_env", "run_cleanup"])
        return report

    # ------------------------------------------------------------ 清理主体(§2.8.4 的六步顺序)
    def cleanup_once(self, *, now_ms: Optional[int] = None, retention_days: Optional[int] = None) -> CleanupReport:
        now = now_ms if now_ms is not None else self._clock()
        days = retention_days if retention_days is not None else self.retention_days_effective
        cap = maintenance.retention_upper_cap(self._store.retention_critical_cap, retention_days)
        rep = maintenance.CleanupReport(started_ms=now, retention_days=days)
        before = self._disk_footprint_mb()

        self._configure_store_retention()
        from .ossbox.retention import cleanup_retained_hosts
        retained = cleanup_retained_hosts(self._store, self.data_dir, now_ms=now, limit=self.cfg.cleanup_batch, cleanup_cap=cap)
        for key, value in retained.items():
            rep.bump("retained_host_" + key, value)
        while True:
            expired = self._store.expire_capture_sources(now_ms=now, days=self.cfg.messages_days,
                limit=self.cfg.cleanup_batch, cleanup_cap=cap)
            rep.bump("native_capture_source_scrubbed", expired)
            if expired < self.cfg.cleanup_batch:
                break
        self._purge_messages(rep, now, self.cfg.messages_days, cap)  # ① scoped overrides, then independent caps
        self._purge_media(rep, now)                     # ②
        self._purge_raw(rep, now)                       # ③
        self._purge_mail_archive(rep, now)              # ④
        self._purge_rows(rep, now, cap)                 # ⑤ independent per-class defaults
        self._purge_cores(rep, now)                     # ⑥

        rep.finished_ms = self._clock()
        rep.freed_mb = max(0.0, before - self._disk_footprint_mb())
        # R6-30 / #109:P-RES「最近一次清理时间 / 清出 MB」的唯一来源
        self._store.settings_set("system.last_cleanup", {"at": maintenance.iso8601(rep.finished_ms), "freed_mb": round(rep.freed_mb, 2)},
                                 actor="system:maintenance", now_ms=rep.finished_ms)
        self._store.insert_audit(kind="system", transport="local", actor="system:maintenance", action="retention.cleanup",
                                 detail={"retention_days": days, "deleted": rep.deleted, "files_removed": rep.files_removed,
                                         "freed_mb": round(rep.freed_mb, 2)}, now_ms=rep.finished_ms)
        return rep

    def _disk_footprint_mb(self) -> float:
        return self.db_size_mb() + maintenance.dir_size_mb(maintenance.os.path.join(self.data_dir, "media")) \
            + maintenance.dir_size_mb(maintenance.os.path.join(self.data_dir, "mail", "archive")) + maintenance.dir_size_mb(maintenance.os.path.join(self.data_dir, "cores"))

    # -- 批量删(每批 cleanup_batch 行;§2.8.4「每批 5000 行」)
    def _purge_by_rowid(self, table: str, ts_col: str, cutoff_ms: int, *, extra_where: str = "") -> int:
        total, batch = 0, self.cfg.cleanup_batch
        where = f"{ts_col} < ?" + (f" AND {extra_where}" if extra_where else "")
        while True:
            with maintenance._tx(self._store) as c:
                ids = [r[0] for r in c.execute(f"SELECT rowid FROM {table} WHERE {where} LIMIT ?", (cutoff_ms, batch))]
                if not ids:
                    return total
                c.execute(f"DELETE FROM {table} WHERE rowid IN ({','.join('?' * len(ids))})", ids)
            total += len(ids)
            if len(ids) < batch:
                return total

    # -- ① messages(FTS 由触发器同步;被删行引用的 media.ref_count 递减)
    def _purge_messages(self, rep: CleanupReport, now: int, days: int, cap: int) -> None:
        batch = self.cfg.cleanup_batch
        while True:
            with maintenance._tx(self._store) as c:
                rows = c.execute(f"""SELECT m.rowid AS rowid,m.id,m.media_json FROM messages m
                    LEFT JOIN accounts a ON a.id=m.account_id
                    LEFT JOIN sessions s ON s.id=m.session_id AND s.account_id=m.account_id
                        AND s.identity_epoch=m.identity_epoch
                    WHERE m.ts_ms < ? - {maintenance.MESSAGE_DAYS_SQL} * ? LIMIT ?""",
                    (now,days,cap,maintenance.DAY_MS,batch)).fetchall()
                if not rows:
                    return
                for r in rows:
                    for mid in maintenance._media_ids(r["media_json"]):
                        c.execute("UPDATE media SET ref_count = MAX(0, ref_count - 1), last_ref_ms=? WHERE id=?", (now, mid))
                c.execute(f"DELETE FROM messages WHERE rowid IN ({','.join('?' * len(rows))})", [r["rowid"] for r in rows])
            rep.bump("messages", len(rows))
            if len(rows) < batch:
                return

    # -- ② 媒体(到期独立于引用计数;孤儿按 orphan_grace_h)
    def _purge_media(self, rep: CleanupReport, now: int) -> None:
        cutoff = now - self.cfg.media_days * 86400_000
        expired: list[int] = []
        with maintenance._tx(self._store) as c:
            rows = c.execute("SELECT id, rel_path FROM media WHERE status='ready' AND ready_ms IS NOT NULL AND ready_ms < ?",
                             (cutoff,)).fetchall()
            for r in rows:
                rep.files_removed += maintenance._remove_file(maintenance.os.path.join(self.data_dir, r["rel_path"] or ""))
                c.execute("UPDATE media SET status='expired' WHERE id=?", (r["id"],))
                expired.append(int(r["id"]))
            rep.bump("media_expired", len(rows))
        if expired:
            self._mark_media_json_expired(expired)
        # ref_count=0 且超过 orphan_grace_h ⇒ 连元数据一起删(无论是否到期)
        orphan_cutoff = now - self.media_orphan_grace_h * 3600_000
        with maintenance._tx(self._store) as c:
            rows = c.execute("SELECT id, rel_path FROM media WHERE ref_count=0 AND first_seen_ms < ?", (orphan_cutoff,)).fetchall()
            for r in rows:
                rep.files_removed += maintenance._remove_file(maintenance.os.path.join(self.data_dir, r["rel_path"] or ""))
            if rows:
                c.execute(f"DELETE FROM media WHERE id IN ({','.join('?' * len(rows))})", [r["id"] for r in rows])
            rep.bump("media_rows", len(rows))

    def _mark_media_json_expired(self, media_ids: list[int]) -> None:
        """§2.8.4 ②:``messages.media_json[].state`` 同步改 ``expired``(消息行仍在,只是图取不到 → ``410``)。"""
        ids = set(media_ids)
        with maintenance._tx(self._store) as c:
            for r in c.execute("SELECT rowid, media_json FROM messages WHERE media_json <> '[]'").fetchall():
                try:
                    items = maintenance.json.loads(r["media_json"])
                except ValueError:
                    continue
                changed = False
                for item in items:
                    if isinstance(item, dict) and item.get("media_id") in ids and item.get("state") != "expired":
                        item["state"] = "expired"
                        changed = True
                if changed:
                    c.execute("UPDATE messages SET media_json=? WHERE rowid=?",
                              (maintenance.json.dumps(items, ensure_ascii=False), r["rowid"]))

    # -- ③ raw_ref 文件(删文件 + 置 NULL,免得列指向不存在的文件)
    def _purge_raw(self, rep: CleanupReport, now: int) -> None:
        cutoff = now - self.cfg.raw_days * 86400_000
        self._purge_file_refs(rep, cutoff, "messages", "rowid", "raw_ref", "received_ms", "raw_files")

    # -- ④ 邮件归档 .eml(archived_path 置 NULL、行保留)
    def _purge_mail_archive(self, rep: CleanupReport, now: int) -> None:
        cutoff = now - self.cfg.mail_archive_days * 86400_000
        self._purge_file_refs(rep, cutoff, "mail_inbox", "id", "archived_path", "archived_ms", "mail_archive")

    def _purge_file_refs(self, rep, cutoff, table, row_key, path_key, time_key, counter):
        with maintenance._tx(self._store) as c:
            rows = c.execute(f"SELECT {row_key}, {path_key} FROM {table} WHERE {path_key} IS NOT NULL AND {time_key} < ?",
                             (cutoff,)).fetchall()
            for row in rows:
                rep.files_removed += maintenance._remove_file(maintenance.os.path.join(self.data_dir, row[path_key]))
                c.execute(f"UPDATE {table} SET {path_key}=NULL WHERE {row_key}=?", (row[row_key],))
            rep.bump(counter, len(rows))

    # -- ⑤ 行类超期(commands/results/audit/outbox/mail_*/workflow/health/jobs/idempotency)
    def _purge_rows(self, rep: CleanupReport, now: int, days: int) -> None:
        c = self.cfg
        rep.bump("commands", self._purge_by_rowid("commands", "submitted_ms", now - min(c.commands_days, days) * 86400_000))
        rep.bump("audit_log", self._purge_by_rowid("audit_log", "ts_ms", now - min(c.audit_days, days) * 86400_000))
        # events_outbox:`target='ws'` 的保留由 app 的 outbox_ws_retention 任务管;这里清 webhook 副本。
        # 🔴 总控裁决(rulings R6-58 (ac)):**两类行同一把尺子 = `[events] ws_retention_hours`**;
        # `[retention] events_ws_hours` 已废弃、不再参与判定。
        rep.bump("events_outbox_webhook",
                 self._purge_by_rowid("events_outbox", "ts_ms", now - self.ws_retention_hours * 3600_000,
                                      extra_where="target <> 'ws'"))
        self._purge_mail_inbox(rep, now, min(c.mail_inbox_rows_days, days))
        rep.bump("mail_outbox", self._purge_by_rowid("mail_outbox", "created_ms", now - min(c.mail_inbox_rows_days, days) * 86400_000,
                                                   extra_where="status <> 'SENDING'"))
        rep.bump("mail_cleanup_log", self._purge_by_rowid("mail_cleanup_log", "started_ms", now - min(c.mail_inbox_rows_days, days) * 86400_000))
        rep.bump("workflow_runs", self._purge_by_rowid("workflow_runs", "started_ms", now - days * 86400_000))
        rep.bump("health_raw", self._purge_by_rowid("health_samples", "ts_ms", now - c.health_raw_h * 3600_000,
                                                    extra_where="resolution='raw'"))
        rep.bump("health_1m", self._purge_by_rowid("health_samples", "ts_ms", now - c.health_1m_d * 86400_000,
                                                   extra_where="resolution='1m'"))
        rep.bump("health_1h", self._purge_by_rowid("health_samples", "ts_ms", now - min(c.health_1h_d, days) * 86400_000,
                                                   extra_where="resolution='1h'"))
        rep.bump("jobs", self._purge_by_rowid("jobs", "created_ms", now - c.export_jobs_days * 86400_000))
        # idempotency 行自带 expires_ms(created + idempotency_days),行数少、不分批(WITHOUT ROWID 表)
        with maintenance._tx(self._store) as tx:
            rep.bump("idempotency", tx.execute("DELETE FROM idempotency WHERE expires_ms < ?", (now,)).rowcount)

    def _purge_mail_inbox(self, rep: CleanupReport, now: int, days: int) -> None:
        """🔴 R6-1 配套:删 ``mail_inbox`` 行**之前**,本批 ``pop3`` 且 ``status ∈ NEVER_DELETE`` 的 ``uidl``
        先并进 ``cursors(owner='mail:<mailbox>', kind='pop3_uidl_recent')`` 的最近 2000 个数组(**同事务**),再删。
        否则行一删,``(mailbox, uidl)`` 那层去重随之消失,第 31 天 POP3 一 ``UIDL`` 就把它当新邮件重登记 + 重告警。
        """
        cutoff = now - days * 86400_000
        batch = self.cfg.cleanup_batch
        while True:
            with maintenance._tx(self._store) as c:
                rows = c.execute("SELECT id, mailbox, protocol, status, uidl FROM mail_inbox WHERE received_ms < ? LIMIT ?",
                                 (cutoff, batch)).fetchall()
                if not rows:
                    return
                keep: dict[str, list[str]] = {}
                for r in rows:
                    if r["protocol"] == "pop3" and r["status"] in maintenance.MAIL_NEVER_DELETE and r["uidl"]:
                        keep.setdefault(r["mailbox"], []).append(r["uidl"])
                for mailbox, uidls in keep.items():
                    maintenance._merge_pop3_uidls(c, mailbox, uidls, now)
                c.execute(f"DELETE FROM mail_inbox WHERE id IN ({','.join('?' * len(rows))})", [r["id"] for r in rows])
            rep.bump("mail_inbox", len(rows))
            if len(rows) < batch:
                return

    # -- ⑥ 崩溃转储目录
    def _purge_cores(self, rep: CleanupReport, now: int) -> None:
        cores = maintenance.os.path.join(self.data_dir, "cores")
        cutoff_s = (now - maintenance.CORES_DAYS * 86400_000) / 1000
        n = 0
        if not maintenance.os.path.isdir(cores):
            return
        for name in maintenance.os.listdir(cores):
            path = maintenance.os.path.join(cores, name)
            try:
                if maintenance.os.path.isfile(path) and maintenance.os.path.getmtime(path) < cutoff_s:
                    n += maintenance._remove_file(path)
            except OSError as e:
                rep.errors.append(f"cores:{name}:{e}")
        rep.files_removed += n
        rep.bump("cores", n)

    # ------------------------------------------------------------ VACUUM(§2.8.4:每周日清理后,增量)
    def incremental_vacuum(self, *, now_ms: Optional[int] = None, force: bool = False) -> bool:
        """每周日跑 ``PRAGMA incremental_vacuum``;**不做全量 VACUUM**。返回是否真的跑了。

        ⚠️ 只有建库时设过 ``auto_vacuum=INCREMENTAL`` 才有效(§2.8.4「建库时设定,之后改不了」);
        D-05 之后由 ``Store.open()`` 在库的 ``auto_vacuum`` 还不是 INCREMENTAL 时先执行 ``store.AUTO_VACUUM_PRAGMA``
        (已是 INCREMENTAL 的库不再执行,保 ``--init-db`` 幂等),它不在 ``store.PRAGMAS`` 里。
        """
        now = now_ms if now_ms is not None else self._clock()
        if not force and maintenance.datetime.fromtimestamp(now / 1000, tz=maintenance.TZ_SHANGHAI).weekday() != 6:   # 6 = 周日
            return False
        self._store.con.execute("PRAGMA incremental_vacuum")
        return True

    # ------------------------------------------------------------ 在线备份(§3.3)
    def backup_once(self, *, now_ms: Optional[int] = None) -> str:
        """``sqlite3.Connection.backup()`` 在线拷到 ``<backup_dir>/agent-<yyyymmdd>.db``,保留 ``backup_keep`` 份。"""
        now = now_ms if now_ms is not None else self._clock()
        maintenance.os.makedirs(self.backup_cfg.backup_dir, exist_ok=True)
        stamp = maintenance.datetime.fromtimestamp(now / 1000, tz=maintenance.TZ_SHANGHAI).strftime("%Y%m%d")
        path = maintenance.os.path.join(self.backup_cfg.backup_dir, f"agent-{stamp}.db")
        dest = maintenance.sqlite3.connect(path)
        with closing(dest):
            self._store.con.backup(dest)          # 在线备份:WAL 下不阻塞读,也不需要自己开事务
        kept = self.prune_backups()
        self._store.insert_audit(kind="system", transport="local", actor="system:maintenance", action="db.backup",
                                 detail={"path": path, "kept": kept}, now_ms=now)
        return path

    def prune_backups(self) -> int:
        """只留最新 ``backup_keep`` 份(§3.3「保留 7 份」)。返回保留数。"""
        d = self.backup_cfg.backup_dir
        if not maintenance.os.path.isdir(d):
            return 0
        files = sorted((f for f in maintenance.os.listdir(d) if f.startswith("agent-") and f.endswith(".db")), reverse=True)
        for name in files[self.backup_cfg.backup_keep:]:
            maintenance._remove_file(maintenance.os.path.join(d, name))
        return min(len(files), self.backup_cfg.backup_keep)


from . import maintenance  # Keep legacy dependency injection working in either module import order.
from .maintenance import CleanupReport
