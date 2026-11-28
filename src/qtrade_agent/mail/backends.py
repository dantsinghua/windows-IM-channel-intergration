"""IMAP/POP3/SMTP 的可注入后端 —— 规格:docs/06 §2.1(两条收信循环 + SMTP 发送)、§2.6.5(删除动作的协议差异)。

设计:协议(``Protocol``)定义动作面,``Fake*`` 供测试(不碰网络),``*LibBackend`` 是标准库真实现
(``imaplib``/``poplib``/``smtplib``;**开发容器里绝不实例化、绝不连任何真实邮件账号**)。

异常分类是 §2.1.1 回落判据的**唯一依据**:
- ``MailConnectError``  = 连不上/不支持(connect_refused / connect_timeout / tls_handshake_failed / imap_not_enabled)⇒ 计入回落计数;
- ``MailAuthError``     = 认证失败(535 / ``NO [AUTHENTICATIONFAILED]`` / ``-ERR``)⇒ **不回落**(密码在 POP3 上一样错),发 ``MAIL_AUTH_FAILED``;
- ``MailTransientError``= 其它(网络断、IDLE 异常)⇒ 走 §5「网络断」分支 ``sleep(10)`` 重连,不计入回落计数。
SMTP 另分 ``SmtpPermanentError``(5xx:550/552/553 → 直接 DEAD,不重试)与 ``SmtpTemporaryError``(421/450/451/452 与网络错 → 退避)。
"""
from __future__ import annotations
from contextlib import contextmanager
from typing import Any, Optional, Protocol

from .fake_backends import FakeImap, FakeMessage, FakePop3, FakeSmtp, _headers_of


class MailError(Exception):
    """邮件后端异常基类。"""


class MailConnectError(MailError):
    """连不上/服务商不支持(§2.1.1 回落判据的唯一命中项)。``kind`` ∈ connect_refused|connect_timeout|tls_handshake_failed|imap_not_enabled。"""

    def __init__(self, message: str, *, kind: str = "connect_refused"):
        super().__init__(message)
        self.kind = kind


class MailAuthError(MailError):
    """认证失败——**不是**回落条件(§2.1.1)。"""


class MailTransientError(MailError):
    """其它暂态错误:走 §5「网络断」分支重连,不计入回落计数。"""


class SmtpTemporaryError(MailError):
    """SMTP 4xx 临时码(421/450/451/452)与网络错误:按 ``backoff_s`` 退避(§2.1)。"""


class SmtpPermanentError(MailError):
    """SMTP 5xx 永久码(550 收件人不存在 / 552 超限 / 553):**不重试直接 DEAD**(§2.1)。"""

# ---------------------------------------------------------------------------- 协议
class ImapBackend(Protocol):
    def connect_login(self) -> None: ...
    def capabilities(self) -> set[str]: ...
    def select(self, folder: str, *, readonly: bool = True) -> tuple[int, int]: ...
    def search_uids(self, since_uid: int) -> list[int]: ...
    def fetch_size(self, uid: int) -> int: ...
    def fetch_headers(self, uid: int) -> bytes: ...
    def fetch_raw(self, uid: int) -> bytes: ...
    def create_folder(self, folder: str) -> None: ...
    def uid_move(self, uid: int, dest: str) -> Optional[int]: ...
    def uid_copy(self, uid: int, dest: str) -> Optional[int]: ...
    def store_deleted(self, uid: int) -> None: ...
    def uid_expunge(self, uids: list[int]) -> None: ...
    def expunge_folder(self) -> None: ...
    def search_deleted(self) -> list[int]: ...
    def quota(self) -> Optional[tuple[int, int]]: ...
    def idle_wait(self, timeout_s: float) -> bool: ...
    def logout(self) -> None: ...


class Pop3Backend(Protocol):
    def connect_login(self) -> None: ...
    def stat(self) -> tuple[int, int]: ...
    def uidl(self) -> list[tuple[int, str]]: ...
    def list_size(self, n: int) -> int: ...
    def top(self, n: int, lines: int = 0) -> bytes: ...
    def retr(self, n: int) -> bytes: ...
    def dele(self, n: int) -> None: ...
    def quit(self) -> bool: ...


class SmtpBackend(Protocol):
    def connect_login(self) -> None: ...
    def send(self, from_addr: str, to_addrs: list[str], msg_bytes: bytes) -> str: ...
    def quit(self) -> None: ...


class MailConnection:
    """Common connection options for the standard-library mail transports."""

    def __init__(self, *, host: str, port: int, ssl: bool, user: str, password: str, timeout_s: int = 30):
        self._set_endpoint(host, port, ssl, user, password)
        self.timeout_s = timeout_s
        self._c: Any = None

    def _set_endpoint(self, host, port, ssl, user, password):
        self.host, self.port, self.ssl = host, port, ssl
        self.user, self.password = user, password

    def _open_tls(self, module, plain, secure, upgrade):
        use_ssl = self.ssl
        factory = getattr(module, secure if use_ssl else plain)
        self._c = factory(self.host, self.port, timeout=self.timeout_s)
        if not use_ssl:
            getattr(self._c, upgrade)()

    def _close(self, command):
        try:
            getattr(self._c, command)()
        except Exception:  # noqa: BLE001 —— 关连接失败不该影响主流程
            pass


@contextmanager
def inbound_connection_errors():
    import socket
    import ssl
    try:
        yield
    except (ConnectionRefusedError, socket.gaierror) as e:
        raise MailConnectError(str(e), kind="connect_refused") from e
    except (socket.timeout, TimeoutError) as e:
        raise MailConnectError(str(e), kind="connect_timeout") from e
    except ssl.SSLError as e:
        raise MailConnectError(str(e), kind="tls_handshake_failed") from e

# ---------------------------------------------------------------------------- 标准库真实现(只包协议动作,开发机不跑)
def _uids(data):
    return sorted(map(int, (data[0] or b"").split())) if data else []


class ImapLibBackend(MailConnection):
    """``imaplib`` 实现。163/126/yeah 登录后必须发 ``ID``(§2.1 服务商怪癖),否则 ``EXAMINE`` 报 ``Unsafe Login``。"""

    def __init__(self, *, host: str, port: int, ssl: bool, user: str, password: str,
                 send_id: bool = True, timeout_s: int = 30):
        self._set_endpoint(host, port, ssl, user, password)
        self.send_id, self.timeout_s = send_id, timeout_s
        self._c: Any = None
        self._selected = ""
        self._caps: set[str] = set()

    def connect_login(self) -> None:
        import imaplib
        try:
            with inbound_connection_errors():
                self._open_tls(imaplib, "IMAP4", "IMAP4_SSL", "starttls")
        except imaplib.IMAP4.error as e:
            raise MailConnectError(str(e), kind="imap_not_enabled") from e
        try:
            if self.send_id:
                self._c._simple_command("ID", '("name" "qtrade" "version" "1.0")')   # 163/126/yeah 必须
            self._c.login(self.user, self.password)
        except imaplib.IMAP4.error as e:
            raise MailAuthError(str(e)) from e
        self._caps = {c.decode().upper() for c in (self._c.capabilities or ())}

    def capabilities(self) -> set[str]:
        return set(self._caps)

    def select(self, folder: str, *, readonly: bool = True) -> tuple[int, int]:
        typ, data = self._c.select(f'"{folder}"', readonly=readonly)
        if typ != "OK":
            raise MailTransientError(f"SELECT {folder} 失败:{data!r}")
        self._selected = folder
        exists = int(data[0]) if data and data[0] else 0
        typ, uv = self._c.response("UIDVALIDITY")
        uidvalidity = int(uv[0]) if uv and uv[0] else 0
        return uidvalidity, exists

    def _uid(self, cmd: str, *args: str) -> list[bytes]:
        typ, data = self._c.uid(cmd, *args)
        if typ != "OK":
            raise MailTransientError(f"UID {cmd} 失败:{data!r}")
        return list(data or [])

    def search_uids(self, since_uid: int) -> list[int]:
        data = self._uid("SEARCH", None, f"{max(1, since_uid)}:*")   # type: ignore[arg-type]
        return _uids(data)

    def fetch_size(self, uid: int) -> int:
        data = self._uid("FETCH", str(uid), "(RFC822.SIZE)")
        for item in data:
            if isinstance(item, bytes) and b"RFC822.SIZE" in item:
                tail = item.split(b"RFC822.SIZE", 1)[1]
                digits = b"".join(ch.to_bytes(1, "big") for ch in tail if 48 <= ch <= 57)
                if digits:
                    return int(digits)
        raise MailTransientError(f"取不到 uid {uid} 的 RFC822.SIZE")

    def fetch_headers(self, uid: int) -> bytes:
        return self._fetch_bytes(uid, '(BODY.PEEK[HEADER])', '邮件头')  # 只取头,不取正文(OVERSIZE 分支)

    def fetch_raw(self, uid: int) -> bytes:
        return self._fetch_bytes(uid, '(BODY.PEEK[])', '正文')  # PEEK:不改已读态

    def _fetch_bytes(self, uid, query, label):
        for item in self._uid("FETCH", str(uid), query):
            if isinstance(item, tuple) and len(item) >= 2:
                return item[1]
        raise MailTransientError(f"取不到 uid {uid} 的{label}")

    def create_folder(self, folder: str) -> None:
        self._c.create(f'"{folder}"')

    def uid_move(self, uid: int, dest: str) -> Optional[int]:
        return _copyuid(self._uid("MOVE", str(uid), f'"{dest}"'))

    def uid_copy(self, uid: int, dest: str) -> Optional[int]:
        return _copyuid(self._uid("COPY", str(uid), f'"{dest}"'))

    def store_deleted(self, uid: int) -> None:
        self._uid("STORE", str(uid), "+FLAGS", "(\\Deleted)")

    def uid_expunge(self, uids: list[int]) -> None:
        self._uid("EXPUNGE", ",".join(str(u) for u in uids))

    def expunge_folder(self) -> None:
        self._c.expunge()

    def search_deleted(self) -> list[int]:
        data = self._uid("SEARCH", None, "DELETED")                   # type: ignore[arg-type]
        return _uids(data)

    def quota(self) -> Optional[tuple[int, int]]:
        if "QUOTA" not in self._caps:
            return None
        typ, data = self._c.getquotaroot("INBOX")
        if typ != "OK":
            return None
        for item in (data[1] if len(data) > 1 else []) or []:
            text = item.decode(errors="replace") if isinstance(item, bytes) else str(item)
            if "STORAGE" in text:
                nums = [int(x) for x in text.replace("(", " ").replace(")", " ").split() if x.isdigit()]
                if len(nums) >= 2:
                    return nums[0] * 1024, nums[1] * 1024          # RFC 2087 单位是 KiB
        return None

    def idle_wait(self, timeout_s: float) -> bool:
        """``imaplib`` 无 IDLE 封装:按 §2.1「服务器不宣告 IDLE 就降级轮询」处理,恒返回 False。"""
        return False

    def logout(self) -> None:
        self._close("logout")


def _copyuid(data: list[bytes]) -> Optional[int]:
    """从 ``COPYUID`` 响应里取新 UID(§2.6.5:移动后 UID 变化,``mail_inbox`` 记新夹与新 UID)。"""
    for item in data:
        text = item.decode(errors="replace") if isinstance(item, bytes) else str(item)
        if "COPYUID" in text:
            parts = text.replace("]", " ").split()
            nums = [p for p in parts if p.isdigit()]
            if len(nums) >= 3:
                return int(nums[-1])
    return None


class PopLibBackend(MailConnection):
    """``poplib`` 实现。``DELE`` 只是标记,``QUIT`` 正常结束才生效(§2.1)。"""

    def connect_login(self) -> None:
        import poplib
        with inbound_connection_errors():
            self._open_tls(poplib, "POP3", "POP3_SSL", "stls")
        try:
            self._c.user(self.user)
            self._c.pass_(self.password)
        except poplib.error_proto as e:
            raise MailAuthError(str(e)) from e

    def stat(self) -> tuple[int, int]:
        count, octets = self._c.stat()
        return int(count), int(octets)

    def uidl(self) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        for line in self._c.uidl()[1]:
            text = line.decode(errors="replace") if isinstance(line, bytes) else str(line)
            parts = text.split()
            if len(parts) >= 2 and parts[0].isdigit():
                out.append((int(parts[0]), parts[1]))
        return out

    def list_size(self, n: int) -> int:
        text = self._c.list(n)
        text = text.decode(errors="replace") if isinstance(text, bytes) else str(text)
        return int(text.split()[-1])

    def top(self, n: int, lines: int = 0) -> bytes:
        return b"\r\n".join(self._c.top(n, lines)[1])

    def retr(self, n: int) -> bytes:
        return b"\r\n".join(self._c.retr(n)[1])

    def dele(self, n: int) -> None:
        self._c.dele(n)

    def quit(self) -> bool:
        import poplib
        try:
            resp = self._c.quit()
        except poplib.error_proto:
            return False
        return bool(resp) and resp.startswith(b"+OK")


class SmtpLibBackend(MailConnection):
    """``smtplib`` 实现。``ssl=True`` → ``SMTP_SSL``(465);``ssl=False`` → ``SMTP`` + ``STARTTLS``(失败即失败,不降级明文)。"""

    def connect_login(self) -> None:
        import smtplib
        import socket
        try:
            self._open_tls(smtplib, "SMTP", "SMTP_SSL", "starttls")
        except (ConnectionRefusedError, socket.gaierror, socket.timeout, TimeoutError, OSError) as e:
            raise SmtpTemporaryError(str(e)) from e
        try:
            if self.user:
                self._c.login(self.user, self.password)
        except smtplib.SMTPAuthenticationError as e:
            raise MailAuthError(str(e)) from e      # 535:按「环境故障」退避 + MAIL_AUTH_FAILED(§2.1)
        except smtplib.SMTPException as e:
            raise SmtpTemporaryError(str(e)) from e

    def send(self, from_addr: str, to_addrs: list[str], msg_bytes: bytes) -> str:
        import smtplib
        try:
            self._c.sendmail(from_addr, to_addrs, msg_bytes)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as e:
            code = getattr(e, "smtp_code", None)
            if code is None and isinstance(getattr(e, "recipients", None), dict):
                code = next(iter(e.recipients.values()))[0] if e.recipients else None
            if code is not None and 500 <= int(code) < 600:
                raise SmtpPermanentError(str(e)) from e              # 5xx:不重试直接 DEAD
            raise SmtpTemporaryError(str(e)) from e
        except smtplib.SMTPException as e:
            raise SmtpTemporaryError(str(e)) from e
        return "250 OK"

    def quit(self) -> None:
        self._close("quit")  # noqa: BLE001
