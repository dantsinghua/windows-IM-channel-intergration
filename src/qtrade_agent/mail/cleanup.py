"""邮件定期删除 —— 规格:docs/06 §2.6(判据/归档/三种触发/容量分支/协议差异/周期互斥/归档滚动/日志/失败/磁盘水位)。

🔴 **五处 ``NEVER_DELETE`` 门(R6-1 + R6-26)**——缺一处这条就作废:
① ``eligible()``(``mail_store.inbox_eligible`` 的 SQL 里);② ② 容量循环;③ **③ 按条数 ``max_kept_count``**;
④ IMAP 终态 ``MOVE``/``COPY``+``\\Deleted``(``on_terminal``);⑤ POP3 ``cleanup_pop3`` 的 ``DELE`` 集合。
(§2.1 ``run_cycle()`` 的 OVERSIZE 分支 ``continue`` 不落 move 队列,是门 ④ 的上游保证,在 ``fetcher`` 里。)

⚠️ 两个「满」别混(§2.6.10):**邮件服务器容量满**(服务器侧配额 → 删远端)与**本地磁盘满**(→ 只清本地)。
``delete_on_server`` **只能由邮件服务器侧配额水位触发**,本地磁盘水位永远不触发它(基线 §11.11 [DISK] R4-2)。
"""
from __future__ import annotations
import json
import os
import time
from typing import Any, Optional, Callable

from .backends import MailTransientError
from .cleanup_policy import (
    log, TRIGGER_ARCHIVE_ROTATION, CleanupStats, TRIGGER_RETENTION, TRIGGER_CAPACITY,
    TRIGGER_MAX_KEPT, CleanupPolicy, TRIGGER_MANUAL,
)
from .cleanup_sources import MailboxCleanup
from .codes import (
    MAIL_ALERT_CODES, MAIL_CLEANUP_FAILED, MAIL_PAUSED_DISK_FULL, MAIL_QUOTA_HIGH, OUT_OF_SCOPE,
    OVERSIZE,
)
from .config import MailConfig
from .mail_store import MailStore
from .routes import MailRoute


class MailCleanup(MailboxCleanup, CleanupPolicy):
    """一个邮件账号一份;在 ``mail.inbound`` **同一条线程**里、每轮取信之后执行(§2.6.6,由 fetcher 的 ``cleanup_hook`` 调)。"""

    def __init__(self, mail_store: MailStore, route: MailRoute, cfg: MailConfig, *,
                 clock: Optional[Callable[[], int]] = None, alerts: Any = None,
                 disk_state: Optional[Callable[[], str]] = None):
        self.ms = mail_store
        self.route = route
        self.cfg = cfg
        self.clock = clock or mail_store._now
        self.alerts = alerts
        self.disk_state = disk_state or (lambda: "ok")
        self._fail_rounds: dict[int, int] = {}          # inbox_id → 连续失败轮数(§2.6.9:连续 3 轮告警)
        self.manual_requested = False                    # §2.6.6:手动【立即清理】只置标志,由下一轮线程执行

    @property
    def mailbox(self) -> str:
        return self.route.mailbox_key

    def _alert(self, code: str, *, evidence: Optional[dict[str, Any]] = None, severity: Optional[str] = None) -> None:
        if self.alerts is not None:
            self.alerts.firing(code, subject=f"mailbox:{self.mailbox}",
                               severity=severity or MAIL_ALERT_CODES.get(code, "warn"), evidence=evidence or {})

    # ------------------------------------------------------------------ §2.6.4 容量信息
    def quota(self, backend: Any, protocol: str) -> tuple[Optional[int], Optional[int], str]:
        """返回 ``(used, limit, source)``;``limit is None`` ⇒ 走 §2.6.3 ③「按条数」那条路。"""
        assumed = self.cfg.cleanup.mailbox_quota_mb_assumed * 1024 * 1024
        if protocol == "imap":
            try:
                q = backend.quota()
            except MailTransientError:
                q = None
            if q is not None:
                return int(q[0]), int(q[1]), "imap_quota"
            used = self.ms.inbox_size_sum(mailbox=self.mailbox)           # Σ RFC822.SIZE(范围内、未删)
            return used, (assumed or None), "estimate"
        try:
            _, octets = backend.stat()
        except Exception:                                                 # noqa: BLE001
            return None, (assumed or None), "unknown"
        return int(octets), (assumed or None), "pop3_stat"

    # ------------------------------------------------------------------ 一轮
    def run(self, backend: Any, protocol: str, *, trigger: str = TRIGGER_RETENTION,
            now_ms: Optional[int] = None) -> CleanupStats:
        """§2.6.3 三种触发,顺序 ② 容量 → ③ 条数(仅当拿不到 limit)→ ① 保留期。"""
        stats = CleanupStats(trigger=trigger)
        now = now_ms or self.clock()
        if not (self.cfg.enabled and self.cfg.cleanup.enabled):
            return stats
        disk = self.disk_state()
        if disk == "critical":
            # §2.6.10:整轮跳过归档与删除(本地盘满,该清的是本地,不动用户邮件账号)
            stats.paused_disk = True
            stats.status = "PARTIAL"
            stats.error = "disk_critical"
            self._alert(MAIL_PAUSED_DISK_FULL, evidence={"reason": "disk_critical"})
            self._log(stats, protocol, now, now)
            return stats
        archive_enabled = self.cfg.cleanup.archive_before_delete and disk != "high"   # high:停归档

        started = now
        swept = self.sweep_terminal(backend, protocol)   # §2.6.5 第 1 步:终态邮件先搬进 processed_folder
        used, limit, source = self.quota(backend, protocol)
        stats.quota_used_before, stats.quota_limit, stats.quota_source = used, limit, source

        victims: list[dict[str, Any]] = []
        if limit and used is not None:
            victims += self._pick_capacity(used, limit)                    # ② 容量水位
            stats.trigger = TRIGGER_CAPACITY if victims else stats.trigger
        elif limit is None:
            got = self._pick_max_kept()                                    # ③ 按条数(拿不到容量信息时的最后一道)
            if got:
                victims += got
                stats.trigger = TRIGGER_MAX_KEPT
        victims += self._pick_retention(now)                               # ① 保留期
        # 去重(同一封可能被两条路径同时选中)
        by_id = {}
        for row in victims:
            by_id.setdefault(int(row["id"]), row)
        cands = by_id.values()
        stats.candidates = len(cands)

        uidl2n = {u: n for n, u in backend.uidl()} if protocol == "pop3" else None
        archived_rows: list[dict[str, Any]] = []
        detail_items: list[dict[str, Any]] = list(swept)
        for row in cands:
            if archive_enabled and not row.get("archived_ms"):
                raw = self._raw_of(row, backend, protocol, uidl2n)
                if raw is None and self._gone_on_server(row, backend, protocol, uidl2n):
                    # §2.6.9:服务器上已不存在该封(人先删了)⇒ 记 deleted_ms + reason,**不算失败**
                    self.ms.inbox_mark_deleted(int(row["id"]), now_ms=self.clock(), reason="gone_on_server")
                    stats.deleted += 1
                    detail_items.append({"inbox_id": row["id"], "action": "gone_on_server"})
                    continue
                if not self.archive(row, raw):
                    stats.failed += 1
                    n = self._fail_rounds.get(int(row["id"]), 0) + 1
                    self._fail_rounds[int(row["id"])] = n
                    detail_items.append({"inbox_id": row["id"], "action": "ARCHIVE_FAILED"})
                    if n >= self.cfg.cleanup.stall_alert_rounds:
                        self._alert(MAIL_CLEANUP_FAILED, evidence={"inbox_id": row["id"], "rounds": n})
                    continue                                               # 归档失败 → 本轮不删该邮件
                stats.archived += 1
                self._fail_rounds.pop(int(row["id"]), None)
            elif not archive_enabled:
                # §2.6.10 high:只标 deleted_ms、不落 .eml/sidecar;reason += archive_skipped_disk_high
                self.ms.inbox_update(int(row["id"]),
                                     reason=(row.get("reason") or "") + ";archive_skipped_disk_high")
            archived_rows.append(self.ms.inbox_get(int(row["id"])) or row)

        if archived_rows:
            if protocol == "imap":
                d, freed, det = self._delete_imap(backend, archived_rows)
            else:
                d, freed, det = self.cleanup_pop3(backend, archived_rows)
            stats.deleted, stats.bytes_freed = d, freed
            detail_items += det

        used_after, _, _ = self.quota(backend, protocol)
        stats.quota_used_after = used_after
        if limit and used_after is not None and used_after / limit >= self.cfg.cleanup.mailbox_quota_watermark:
            # 可删的删光了还超 → 只能人来;**不拿 NEVER_DELETE 两类凑数**
            self._alert(MAIL_QUOTA_HIGH, severity="crit" if used_after / limit >= 0.95 else "warn",
                        evidence={"used": used_after, "limit": limit})
        if stats.trigger == TRIGGER_MAX_KEPT and self.ms.inbox_kept_count(mailbox=self.mailbox) > self.cfg.cleanup.max_kept_count:
            self._alert(MAIL_QUOTA_HIGH, evidence={"reason": "max_kept_exceeded"})

        stats.detail = {
            "items": detail_items,
            # 🔴 R6-26:门真的生效了的唯一可观测证据(P-MAIL 显示「本轮跳过 n 封(永不删)」,§8b 断言点)
            "skipped_oversize": self._count_never(OVERSIZE),
            "skipped_out_of_scope": self._count_never(OUT_OF_SCOPE),
        }
        if stats.failed:
            stats.status = "PARTIAL" if stats.deleted else "FAILED"
        self._log(stats, protocol, started, self.clock())
        return stats

    # ------------------------------------------------------------------ §2.6.2 归档(先归档再删)
    def archive(self, row: dict[str, Any], raw: Optional[bytes]) -> bool:
        """``mail/archive/{yyyymm}/{received_ms}_{inbox_id}.eml`` + sidecar;写盘 → fsync → 校验 ``len == size_bytes``。"""
        if raw is None:
            return False
        yyyymm = time.strftime("%Y%m", time.localtime((row.get("received_ms") or 0) / 1000))
        folder = os.path.join(self.cfg.cleanup.archive_dir, yyyymm)
        path = os.path.join(folder, f"{row.get('received_ms')}_{row['id']}.eml")
        try:
            os.makedirs(folder, exist_ok=True)
            with open(path, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            size = row.get("size_bytes")
            if size is not None and os.path.getsize(path) != int(size):
                os.remove(path)                                            # 校验不过 → 删半成品,本轮不删该邮件
                return False
            with open(os.path.join(folder, f"{row['id']}.json"), "w", encoding="utf-8") as f:
                json.dump({k: row.get(k) for k in ("id", "status", "reason", "trace_id", "from_addr", "subject",
                                                   "received_ms", "size_bytes")}, f, ensure_ascii=False)
        except OSError as e:
            log.warning("mail: 归档失败 %s:%s", path, e)                   # §2.6.9:先判 ENOSPC → DISK_FULL(由调用方分诊)
            return False
        self.ms.inbox_update(int(row["id"]), archived_path=path, archived_ms=self.clock())
        return True

    def _raw_of(self, row: dict[str, Any], backend: Any, protocol: str,
                uidl2n: Optional[dict[str, int]] = None) -> Optional[bytes]:
        """归档要的原文:``keep_raw`` 落过盘就读盘(不重新下载),否则从服务器取。"""
        if row.get("raw_ref") and os.path.exists(row["raw_ref"]):
            try:
                with open(row["raw_ref"], "rb") as f:
                    return f.read()
            except OSError:
                return None
        try:
            if protocol == "imap":
                backend.select(row.get("folder") or "INBOX", readonly=True)
                return backend.fetch_raw(int(row["uid"]))
            n = (uidl2n or {}).get(row.get("uidl"))
            return backend.retr(n) if n else None
        except Exception:                                                  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ §2.6.7 归档自身的滚动清理
    def rotate_archive(self, *, now_ms: Optional[int] = None) -> CleanupStats:
        """每轮清理末尾:删早于 ``archive_retention_days`` 的 ``.eml``/``.json``;``archive_max_mb`` 超出按最旧删到 80%。"""
        stats = CleanupStats(trigger=TRIGGER_ARCHIVE_ROTATION)
        now = now_ms or self.clock()
        root = self.cfg.cleanup.archive_dir
        if not os.path.isdir(root):
            return stats
        # 判据是**文件修改时间**(§2.6.7),比较对象来自文件系统,故 cutoff 也用系统时钟;
        # 行/邮件那两把尺子才用注入时钟(可拨时钟只拨业务时间,拨不动 mtime)。
        cutoff = time.time() - self.cfg.cleanup.archive_retention_days * 86400
        files: list[tuple[float, int, str]] = []
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                p = os.path.join(dirpath, name)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, p))
        for mtime, size, p in sorted(files):
            if mtime >= cutoff:
                continue
            try:
                os.remove(p)
            except OSError:
                continue
            stats.archive_rotated_files += 1
            stats.archive_rotated_bytes += size
            self._clear_archive_ref(p)
        remain = [(m, s, p) for m, s, p in files if os.path.exists(p)]
        total = sum(s for _, s, _ in remain)
        cap = self.cfg.cleanup.archive_max_mb * 1024 * 1024
        if total > cap:
            for mtime, size, p in sorted(remain):
                if total <= cap * 0.8:
                    break
                try:
                    os.remove(p)
                except OSError:
                    continue
                total -= size
                stats.archive_rotated_files += 1
                stats.archive_rotated_bytes += size
                self._clear_archive_ref(p)
        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            if dirpath != root and not dirnames and not filenames:
                try:
                    os.rmdir(dirpath)                                      # 整月目录空了删目录
                except OSError:
                    pass
        self._log(stats, self.route.inbound.protocol, now, self.clock())
        return stats

    def _clear_archive_ref(self, path: str) -> None:
        """归档过期只置空路径,行不删(P-MAIL 显示「归档已过期」;行本身到 ``mail_inbox_rows_days`` 再删)。"""
        with self.ms._store._tx() as c:
            c.execute("UPDATE mail_inbox SET archived_path=NULL WHERE archived_path=?", (path,))
