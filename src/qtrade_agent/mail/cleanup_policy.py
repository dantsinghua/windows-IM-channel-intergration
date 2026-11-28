from __future__ import annotations
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

log = logging.getLogger("qtrade.mail.cleanup")

TRIGGER_RETENTION = "retention"
TRIGGER_CAPACITY = "capacity"
TRIGGER_MAX_KEPT = "max_kept"           # 🔴 R6-26/R6-31:第三条会删远端的路径,02 DDL 的 CHECK 已补此值
TRIGGER_MANUAL = "manual"
TRIGGER_ARCHIVE_ROTATION = "archive_rotation"


@dataclass
class CleanupStats:
    trigger: str = TRIGGER_RETENTION
    candidates: int = 0
    archived: int = 0
    deleted: int = 0
    failed: int = 0
    bytes_freed: int = 0
    quota_used_before: Optional[int] = None
    quota_used_after: Optional[int] = None
    quota_limit: Optional[int] = None
    quota_source: str = "unknown"
    archive_rotated_files: int = 0
    archive_rotated_bytes: int = 0
    status: str = "OK"
    error: Optional[str] = None
    detail: dict[str, Any] = field(default_factory=dict)
    paused_disk: bool = False


class CleanupPolicy:

    def _count_never(self, status: str) -> int:
        r = self.ms.con.execute(
            "SELECT COUNT(*) AS n FROM mail_inbox WHERE mailbox=? AND deleted_ms IS NULL AND status=?",
            (self.mailbox, status)).fetchone()
        return int(r["n"])

    def _without_pending_receipts(self, rows):
        return (row for row in rows if not self.ms.outbox_has_pending_receipt(int(row["id"])))

    def _pick_retention(self, now: int) -> list[dict[str, Any]]:
        """① 按保留期(每 ``cleanup_interval_min`` 一轮);``DONE`` 但回执还在队列里的不删(§2.6.1 末)。"""
        rows = self.ms.inbox_eligible(mailbox=self.mailbox,
                                      retention_ms=self.cfg.cleanup.retention_days * 86400_000, now_ms=now,
                                      archive_required=False, limit=self.cfg.cleanup.cleanup_batch)
        return list(self._without_pending_receipts(rows))

    def _pick_capacity(self, used: int, limit: int) -> list[dict[str, Any]]:
        """② 按容量水位:``usage/limit ≥ watermark`` 时删到 ``(watermark − 0.1) × limit``(滞回 10%)。"""
        wm = self.cfg.cleanup.mailbox_quota_watermark
        if limit <= 0 or used / limit < wm:
            return []
        target = (wm - 0.1) * limit
        picked: list[dict[str, Any]] = []
        rows = self.ms.inbox_terminal_oldest(mailbox=self.mailbox, limit=self.cfg.cleanup.cleanup_batch)
        for row in self._without_pending_receipts(rows):
            picked.append(row)
            used -= int(row.get("size_bytes") or 0)
            if used <= target:
                break
        return picked

    def _pick_max_kept(self) -> list[dict[str, Any]]:
        """③ 按条数 ``max_kept_count``:分母与候选**都**不含 ``NEVER_DELETE``(🔴 R6-26)。"""
        over = self.ms.inbox_kept_count(mailbox=self.mailbox) - self.cfg.cleanup.max_kept_count
        if over <= 0:
            return []
        rows = self.ms.inbox_terminal_oldest(mailbox=self.mailbox, limit=over)
        return list(self._without_pending_receipts(rows))

    def _log(self, stats: CleanupStats, protocol: str, started: int, finished: int) -> int:
        return self.ms.cleanup_log_insert(
            started_ms=started, finished_ms=finished, trigger=stats.trigger, protocol=protocol,
            folder=self.route.inbound.folders[0] if protocol == "imap" and self.route.inbound.folders else "",
            candidates=stats.candidates, archived=stats.archived, deleted=stats.deleted, failed=stats.failed,
            bytes_freed=stats.bytes_freed, quota_used_before=stats.quota_used_before,
            quota_used_after=stats.quota_used_after, quota_limit=stats.quota_limit,
            quota_source=stats.quota_source, archive_rotated_files=stats.archive_rotated_files,
            archive_rotated_bytes=stats.archive_rotated_bytes, status=stats.status, error=stats.error,
            detail=stats.detail)

    # ------------------------------------------------------------------ §2.6.7 行清理(本地行,不是服务器上的邮件)
    def purge_rows(self, *, now_ms: Optional[int] = None) -> int:
        now = now_ms or self.clock()
        older = now - self.cfg.retention.mail_inbox_rows_days * 86400_000
        return self.ms.purge_inbox_rows(owner=self.route.cursor_owner, older_than_ms=older, now_ms=now)
