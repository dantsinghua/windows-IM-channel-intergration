from __future__ import annotations
import logging
from dataclasses import dataclass, field
from typing import Any, Optional
from ..events import iso8601
from .backends import MailAuthError, MailConnectError, MailTransientError
from .codes import MAIL_AUTH_FAILED, MAIL_INBOUND_STALLED, MAIL_PROTOCOL_FALLBACK

log = logging.getLogger("qtrade.mail.fetcher")

#: §2.1.1「判据只认『连不上 / 不支持』」——这四种 kind 才计入回落计数
FALLBACK_ERROR_KINDS = frozenset({"connect_refused", "connect_timeout", "tls_handshake_failed", "imap_not_enabled"})


@dataclass
class RawMail:
    """一封取回来的信(或超限时只有头的元数据)。``oversize=True`` 时 ``raw`` 只是邮件头。"""
    mailbox: str
    protocol: str
    folder: str
    size_bytes: int
    raw: bytes
    uid: Optional[int] = None
    uidvalidity: Optional[int] = None
    uidl: Optional[str] = None
    oversize: bool = False


@dataclass
class FetchStats:
    fetched: int = 0
    oversize: int = 0
    skipped: int = 0            # 已见(去重键命中)
    errors: int = 0
    paused_disk: bool = False
    statuses: list[str] = field(default_factory=list)


class FetchHealth:

    # ------------------------------------------------------------------ §2.1.1 回落状态机
    def _on_imap_cycle_error(self, st: dict[str, Any], err: Exception) -> None:
        """``on_imap_cycle_error(err)``(§2.1.1 伪代码逐分支)。"""
        if isinstance(err, MailConnectError) and err.kind in FALLBACK_ERROR_KINDS:
            self._on_imap_connect_error(st, err)
        elif isinstance(err, MailAuthError):
            self._alert(MAIL_AUTH_FAILED, subject=f"mailbox:{self.mailbox}", evidence={"last_error": str(err)})
        else:
            st["last_error"] = str(err)                                   # 走 §5「网络断」分支,不计入回落计数
            self._save(st)

    def _on_imap_connect_error(self, st: dict[str, Any], err: MailConnectError) -> None:
        fb = self.route.inbound.fallback
        st["imap_consecutive_failures"] = int(st.get("imap_consecutive_failures", 0)) + 1
        st["last_error"] = str(err)
        if st["imap_consecutive_failures"] >= fb.after_failures and fb.enabled and fb.host:
            if st["effective_protocol"] != "pop3":
                st["effective_protocol"] = "pop3"
                st["fallback_since"] = self.clock()
                st["fallback_reason"] = str(err)       # 02 §2.2.9 E-1 回落状态 `{…, since_ms, reason}`;#56 `fallback.reason` 的源
                # 事件时间一律 ISO 8601(00 §6「时间(API/**事件**/邮件)」);此前 `since` 是毫秒整数
                self._alert(MAIL_PROTOCOL_FALLBACK, subject=f"mailbox:{self.mailbox}",
                            evidence={"last_error": str(err), "since": iso8601(int(st["fallback_since"]))})
        elif not fb.host:
            # `host` 空 ⇒ 不回落只告警 MAIL_INBOUND_STALLED(§2.1.1)
            self._alert(MAIL_INBOUND_STALLED, subject=f"mailbox:{self.mailbox}", evidence={"last_error": str(err)})
        self._save(st)

    def _maybe_recheck_imap(self, st: dict[str, Any]) -> None:
        """回落期间每 ``fallback.recheck_min``(30 min)试连一次 IMAP:成功 → 切回、同键 ``state=resolved``、水位从上次继续。"""
        now = self.clock()
        last = int(st.get("last_recheck_ms") or 0)
        if now - last < self.route.inbound.fallback.recheck_min * 60 * 1000:
            return
        st["last_recheck_ms"] = now
        self._save(st)
        if self.imap_factory is None:
            return
        backend = self.imap_factory()
        try:
            backend.connect_login()
            backend.capabilities()
        except (MailConnectError, MailAuthError, MailTransientError):
            return
        finally:
            try:
                backend.logout()
            except Exception:                                            # noqa: BLE001
                pass
        st = self.state()
        st["effective_protocol"] = "imap"
        st["imap_consecutive_failures"] = 0
        st["fallback_since"] = None
        st["fallback_reason"] = None
        self._save(st)
        self._resolve(MAIL_PROTOCOL_FALLBACK, subject=f"mailbox:{self.mailbox}")

    # ------------------------------------------------------------------ 02 #56 GET /mail/status 的 inbound 段
    def status(self) -> dict[str, Any]:
        """#56 ``inbound`` 段,键名以 **02 #56 逐字**为准(总控 2026-09-21 裁决:06 §2.7 的
        ``configured_protocol/effective_protocol/fallback_since`` 是旧名,控制台 ``MailRouteStatus`` 照 02 写)。

        ``quota`` 不在这里:它的源是清理轮的 ``mail_cleanup_log``,由 ``MailService.status`` 补。
        状态行(``cursors`` 的 ``protocol_state``)里仍存旧名 + 毫秒,只有出参改名、转 ISO(00 §6)。
        """
        st = self.state()
        folders = []
        for f in self.route.inbound.folders:
            uv, last_uid = self.ms.imap_watermark(self.owner, f)
            folders.append({"name": f, "uidvalidity": uv, "last_uid": last_uid})
        configured, active = st["configured_protocol"], st["effective_protocol"]
        since, last_ok = st.get("fallback_since"), st.get("last_success_ms")
        fallback = None
        if active != configured:                                       # E-1:两者不等即回落中;不回落 ⇒ null
            fallback = {"since_at": iso8601(int(since)) if since else None, "reason": st.get("fallback_reason")}
        return {
            "protocol_configured": configured,
            "protocol_active": active,
            "fallback": fallback,
            "folders": folders,
            "last_success_at": iso8601(int(last_ok)) if last_ok else None,
            "last_error": st.get("last_error"),
            "idle_supported": self.route.inbound.idle,
            "consecutive_failures": int(st.get("imap_consecutive_failures", 0)),
        }

    def check_stalled(self, *, now_ms: Optional[int] = None) -> bool:
        """§2.7 ``MAIL_INBOUND_STALLED``:``now - last_success_at > max(3 × poll_interval_s, 10min)``;> 1h 升 crit。"""
        now = now_ms or self.clock()
        st = self.state()
        last = int(st.get("last_success_ms") or 0)
        if last <= 0:
            return False
        idle_ms = now - last
        threshold = max(3 * self.route.inbound.poll_interval_s * 1000, 10 * 60 * 1000)
        if idle_ms <= threshold:
            return False
        # evidence 时间一律 ISO(00 §6「事件」+ 06 §2.7 告警样例 `"last_success_at":"…"`);此前是毫秒整数
        self._alert(MAIL_INBOUND_STALLED, subject=f"mailbox:{self.mailbox}",
                    severity="crit" if idle_ms > 3600 * 1000 else "warn",
                    evidence={"last_success_at": iso8601(last), "last_error": st.get("last_error"),
                              "protocol": st["effective_protocol"]})
        return True
