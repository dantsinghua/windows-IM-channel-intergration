"""取信 —— 规格:docs/06 §2.1(IMAP/POP3 两条收信循环 + ``run_cycle()``)、§2.1.1(IMAP → POP3 自动回落 E-1)、§2.6.10(磁盘三级水位)。

🔴 SIZE 门必须在循环里(R5-6):先只取大小(``RFC822.SIZE`` / POP3 ``LIST``),超 ``max_message_bytes`` 就
**只登记元数据、绝不取正文**,`status=OVERSIZE`、告警 ``MAIL_MSG_OVERSIZE``、``continue`` 直接进下一封
——**不落 ``on_terminal()`` 的 MOVE 队列**(R6-1:``OVERSIZE ∈ NEVER_DELETE``),水位照常推进、不卡后续。

🔴 磁盘 ``critical``(< 1 GB,§2.6.10):本轮**不 ``RETR``/不 ``FETCH BODY``、不 ``ingest``**,
**邮件留在服务器不删、绝不推进 UID/UIDL 水位、绝不标已处理**(否则恢复后这批邮件永远补收不回来 = 丢邮件)。
"""
from __future__ import annotations
from typing import Any, Optional, Callable

from .backends import MailAuthError, MailConnectError, MailTransientError
from .codes import (
    MAIL_AUTH_FAILED, MAIL_INBOUND_STALLED, MAIL_MSG_OVERSIZE, OVERSIZE, MAIL_ALERT_CODES,
    MAIL_PAUSED_DISK_FULL,
)
from .config import MailConfig
from .fetch_health import log, RawMail, FetchStats, FetchHealth, FALLBACK_ERROR_KINDS
from .mail_store import MailStore
from .routes import MailRoute


class MailFetcher(FetchHealth):
    """一个物理邮件账号(``mailbox_key``)一个实例 —— §2.15.3「一个物理邮件账号一条读线程」。

    ``ingest`` 回调 = ``ingest.MailIngest.ingest_raw``,返回该封的 ``mail_inbox.status``;
    ``cleanup_hook`` 在同一轮取信之后执行(§2.6.6:IMAP 在 ``run_cycle()`` 之后、进 IDLE 之前;POP3 同一会话)。
    """

    def __init__(self, route: MailRoute, mail_store: MailStore, cfg: MailConfig, *,
                 imap_factory: Optional[Callable[[], Any]] = None,
                 pop3_factory: Optional[Callable[[], Any]] = None,
                 ingest: Optional[Callable[[RawMail], str]] = None,
                 alerts: Any = None, clock: Optional[Callable[[], int]] = None,
                 disk_state: Optional[Callable[[], str]] = None,
                 cleanup_hook: Optional[Callable[[Any, str], None]] = None):
        self.route = route
        self.ms = mail_store
        self.cfg = cfg
        self.imap_factory, self.pop3_factory = imap_factory, pop3_factory
        self.ingest = ingest
        self.alerts = alerts
        self.clock = clock or mail_store._now
        self.disk_state = disk_state or (lambda: "ok")
        self.cleanup_hook = cleanup_hook

    # ------------------------------------------------------------------ 状态(§2.1.1;落 cursors(owner, protocol_state))
    @property
    def owner(self) -> str:
        return self.route.cursor_owner

    @property
    def mailbox(self) -> str:
        return self.route.mailbox_key

    def state(self) -> dict[str, Any]:
        st = dict(self.ms.protocol_state(self.owner))
        st.setdefault("configured_protocol", self.route.inbound.protocol)
        st.setdefault("effective_protocol", self.route.inbound.protocol)
        st.setdefault("imap_consecutive_failures", 0)
        return st

    def _save(self, st: dict[str, Any]) -> None:
        self.ms.protocol_state_set(self.owner, st)

    @property
    def effective_protocol(self) -> str:
        return str(self.state()["effective_protocol"])

    def _alert(self, code: str, *, subject: str, evidence: Optional[dict[str, Any]] = None,
               severity: Optional[str] = None) -> None:
        if self.alerts is None:
            return
        self.alerts.firing(code, subject=subject, severity=severity or MAIL_ALERT_CODES.get(code, "warn"),
                           evidence=evidence or {})

    def _resolve(self, code: str, *, subject: str) -> None:
        if self.alerts is not None:
            self.alerts.resolve(code, subject=subject)

    # ------------------------------------------------------------------ 一轮
    def run_once(self) -> FetchStats:
        """跑一轮取信(按当前生效协议),含 §2.1.1 的错误分诊与回落/回切。"""
        stats = FetchStats()
        if not (self.cfg.enabled and self.route.inbound.enabled):
            return stats
        if self.disk_state() == "critical":
            # §2.6.10 critical:不 RETR/不 FETCH BODY、不 ingest、不推进水位、不标已处理
            stats.paused_disk = True
            self._alert(MAIL_PAUSED_DISK_FULL, subject=f"mailbox:{self.mailbox}",
                        evidence={"reason": "disk_critical"})
            return stats
        self._resolve(MAIL_PAUSED_DISK_FULL, subject=f"mailbox:{self.mailbox}")

        st = self.state()
        if st["effective_protocol"] == "pop3" and st["configured_protocol"] == "imap":
            self._maybe_recheck_imap(st)
            st = self.state()

        cycle = self._run_imap if st["effective_protocol"] == "imap" else self._run_pop3
        return cycle(st, stats)

    def _deliver(self, mail: RawMail) -> str:
        if self.ingest is None:
            return "RECEIVED"
        return self.ingest(mail)

    def _record_fetch(self, stats: FetchStats, mail: RawMail) -> None:
        oversize, size = mail.oversize, mail.size_bytes
        uid, uidl, folder = mail.uid, mail.uidl, mail.folder
        status = self._deliver(mail)
        if oversize:
            stats.oversize += 1
        else:
            stats.fetched += 1
        stats.statuses.append(status)
        if oversize and status == OVERSIZE:
            if uid is None:
                key, detail = uidl, {"uidl": uidl}
            else:
                key, detail = uid, {"uid": uid, "folder": folder}
            self._alert(MAIL_MSG_OVERSIZE, subject=f"inbox:{self.mailbox}:{key}",
                        evidence={"size_bytes": size, **detail})

    def _run_imap(self, st: dict[str, Any], stats: FetchStats) -> FetchStats:
        return self._run_protocol(st, stats, "imap")

    def _run_pop3(self, st: dict[str, Any], stats: FetchStats) -> FetchStats:
        return self._run_protocol(st, stats, "pop3")

    def _run_protocol(self, st, stats, protocol):
        imap = protocol == "imap"
        factory = self.imap_factory if imap else self.pop3_factory
        backend = factory() if factory else None
        if backend is None:
            return stats
        try:
            backend.connect_login()
        except (MailConnectError, MailAuthError, MailTransientError) as e:
            if imap and isinstance(e, MailConnectError):
                self._on_imap_connect_error(st, e)
            else:
                st["last_error"] = str(e)
                self._save(st)
                if isinstance(e, MailAuthError):
                    # §2.1.1:认证失败**不回落**——密码在 IMAP 上错,在 POP3 上一样错;回落只会把一次告警变成两次
                    self._alert(MAIL_AUTH_FAILED, subject=f"mailbox:{self.mailbox}", evidence={"last_error": str(e)})
            stats.errors += 1
            return stats
        try:
            (self.run_cycle_imap if imap else self.run_cycle_pop3)(backend, stats)
            if self.cleanup_hook is not None:
                # §2.6.6:同一线程、run_cycle() 之后、进 IDLE 之前
                # §2.1 循环末尾 cleanup_pop3(pop):同一会话里 DELE
                self.cleanup_hook(backend, protocol)
            st = self.state()
            if imap:
                st["imap_consecutive_failures"] = 0
            st["last_success_ms"] = self.clock()
            st["last_error"] = None
            self._save(st)
            self._resolve(MAIL_INBOUND_STALLED, subject=f"mailbox:{self.mailbox}")
            if imap:
                self._resolve(MAIL_AUTH_FAILED, subject=f"mailbox:{self.mailbox}")
        finally:
            (backend.logout if imap else backend.quit)()
        return stats

    # ------------------------------------------------------------------ §2.1 run_cycle()(IMAP)
    def run_cycle_imap(self, backend: Any, stats: Optional[FetchStats] = None) -> FetchStats:
        stats = stats or FetchStats()
        inb = self.route.inbound
        budget = inb.max_retr_per_round
        for folder in inb.folders:
            if budget <= 0:
                break
            uidvalidity, _ = backend.select(folder, readonly=True)       # BODY.PEEK + SELECT readonly:不改已读态
            stored_uv, last_uid = self.ms.imap_watermark(self.owner, folder)
            if stored_uv is not None and stored_uv != uidvalidity:
                last_uid = 0                                             # UIDVALIDITY 变了 → 水位清零全量重扫
                log.warning("mail: %s/%s UIDVALIDITY 由 %s 变 %s,水位清零重扫", self.mailbox, folder, stored_uv, uidvalidity)
            # IMAP 规定 `n:*` 至少返回最大 UID,会把最后一封重复给回来 —— 再过滤一次 > last_uid
            uids = sorted({u for u in backend.search_uids(last_uid + 1) if u > last_uid})
            for uid in uids:
                if budget <= 0:
                    break
                budget -= 1
                try:
                    size = backend.fetch_size(uid)                       # 🔴 先只取大小、不取正文
                    oversize = size > inb.max_message_bytes
                    # SIZE 超限时只登记元数据，不取正文、不进入 MOVE 队列（R6-1）。
                    raw = backend.fetch_headers(uid) if oversize else backend.fetch_raw(uid)
                    self._record_fetch(stats, RawMail(mailbox=self.mailbox, protocol="imap", folder=folder,
                                                      size_bytes=size, raw=raw, uid=uid, uidvalidity=uidvalidity,
                                                      oversize=oversize))
                except MailTransientError:
                    stats.errors += 1
                    # 水位只能覆盖成功处理的前缀。下轮先重取本封，再处理同文件夹后续 UID。
                    log.warning("mail: IMAP fetch deferred for folder=%s uid=%s", folder, uid)
                    break
                # 水位照常推进(下轮 SEARCH 搜不到它,只告警一次)
                last_uid = uid
                self.ms.imap_watermark_set(self.owner, folder, uidvalidity=uidvalidity, last_uid=last_uid)
            self.ms.imap_watermark_set(self.owner, folder, uidvalidity=uidvalidity, last_uid=last_uid)
        return stats

    # ------------------------------------------------------------------ §2.1 POP3 收信循环
    def run_cycle_pop3(self, backend: Any, stats: Optional[FetchStats] = None) -> FetchStats:
        stats = stats or FetchStats()
        inb = self.route.inbound
        count, octets = backend.stat()
        self.ms.pop3_stat_set(self.owner, count=count, octets=octets)    # 记进 mail monitor(§2.7)
        budget = inb.max_retr_per_round
        for n, uidl in backend.uidl():
            if budget <= 0:
                break
            # 已见(真去重靠唯一索引)
            # §2.9.3 快速过滤 + R6-26:行清理后不复发
            seen = self.ms.inbox_by_uidl(self.mailbox, uidl)
            if (seen is not None and seen["status"] != "RECEIVED"
                    or uidl in self.ms.uidl_recent(self.owner)):
                stats.skipped += 1
                continue
            budget -= 1
            size = backend.list_size(n)                                  # 🔴 先只取字节数、不取正文
            oversize = size > inb.max_message_bytes
            # 只登记元数据;绝不 RETR
            # 无 PEEK,POP3 也没有已读态;过门后才取正文
            # 🔴 R6-1:本轮不 DELE、往后每轮也不 DELE
            raw = backend.top(n, 0) if oversize else backend.retr(n)
            try:
                self._record_fetch(stats, RawMail(mailbox=self.mailbox, protocol="pop3", folder="",
                                                  size_bytes=size, raw=raw, uidl=uidl, oversize=oversize))
            except MailTransientError:
                stats.errors += 1
        return stats
