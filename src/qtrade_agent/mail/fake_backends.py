from __future__ import annotations
from dataclasses import dataclass, field
from typing import Optional


def _imap_error(message):
    from .backends import MailTransientError
    return MailTransientError(message)


def _login(client):
    if client.raise_on_connect is not None:
        raise client.raise_on_connect
    client.logged_in = True


def _headers_of(raw: bytes) -> bytes:
    """取原文的头部分(到第一个空行为止);``IMAP BODY.PEEK[HEADER]`` / ``POP3 TOP n 0`` 的等价物。"""
    for sep in (b"\r\n\r\n", b"\n\n"):
        head, found, _ = raw.partition(sep)
        if found:
            return head + sep
    return raw

# ---------------------------------------------------------------------------- 假实现(测试用;不碰网络)
@dataclass
class FakeMessage:
    uid: int
    raw: bytes
    size: Optional[int] = None          # None = len(raw);用于造「大信」而不真的造 25 MB 字节
    flags: set[str] = field(default_factory=set)

    @property
    def size_bytes(self) -> int:
        return self.size if self.size is not None else len(self.raw)


class FakeImap:
    """假 IMAP 服务器 + 客户端(一体)。``folders`` 为 ``{夹名: [FakeMessage]}``,UID 全局递增。"""

    def __init__(self, *, caps: Optional[set[str]] = None, uidvalidity: int = 1,
                 quota_used: Optional[int] = None, quota_limit: Optional[int] = None):
        self.caps = set(caps if caps is not None else {"IMAP4REV1", "IDLE", "UIDPLUS", "MOVE", "QUOTA", "ID"})
        self.folders: dict[str, list[FakeMessage]] = {"INBOX": [], "Junk": []}
        self.uidvalidity = uidvalidity
        self.quota_used, self.quota_limit = quota_used, quota_limit
        self.selected = "INBOX"
        self.logged_in = False
        self._next_uid = 1
        self.expunged: list[int] = []               # 真删过的 UID(验收断言用)
        self.moved: list[tuple[int, str]] = []      # (uid, dest)
        self.raise_on_connect: Optional[Exception] = None
        self.raise_on_fetch: Optional[Exception] = None
        self.idle_pending = False
        self.id_sent = False

    # ---- 造数据(测试侧)
    def add(self, raw: bytes, *, folder: str = "INBOX", size: Optional[int] = None) -> int:
        uid = self._next_uid
        self._next_uid += 1
        self.folders.setdefault(folder, []).append(FakeMessage(uid, raw, size))
        return uid

    def find(self, uid: int, folder: Optional[str] = None) -> Optional[FakeMessage]:
        return next((m for m in self.folders.get(folder or self.selected, []) if m.uid == uid), None)

    def uids_in(self, folder: str) -> list[int]:
        return [m.uid for m in self.folders.get(folder, [])]

    # ---- 协议面
    def connect_login(self) -> None:
        _login(self)
        self.id_sent = True

    def capabilities(self) -> set[str]:
        return set(self.caps)

    def select(self, folder: str, *, readonly: bool = True) -> tuple[int, int]:
        self.folders.setdefault(folder, [])
        self.selected = folder
        return self.uidvalidity, len(self.folders[folder])

    def search_uids(self, since_uid: int) -> list[int]:
        msgs = self.folders.get(self.selected, [])
        if not msgs:
            return []
        # IMAP 规定 `n:*` 至少返回最大 UID —— 照真服务器把最后一封也塞回来,由调用方过滤 > last_uid
        got = [m.uid for m in msgs if m.uid >= since_uid]
        return sorted(got or [msgs[-1].uid])

    def _message(self, uid):
        message = self.find(uid)
        if message is None:
            raise _imap_error(f"uid {uid} 不存在")
        return message

    def fetch_size(self, uid: int) -> int:
        return self._message(uid).size_bytes

    def fetch_headers(self, uid: int) -> bytes:
        """``BODY.PEEK[HEADER]``:只取头,**不是正文**——OVERSIZE 分支「只登记元数据」用(§2.1 / §5)。"""
        return _headers_of(self._message(uid).raw)

    def fetch_raw(self, uid: int) -> bytes:
        if self.raise_on_fetch is not None:
            raise self.raise_on_fetch
        return self._message(uid).raw

    def create_folder(self, folder: str) -> None:
        self.folders.setdefault(folder, [])

    def uid_move(self, uid: int, dest: str) -> Optional[int]:
        if "MOVE" not in self.caps:
            raise _imap_error("服务器不支持 MOVE")
        return self._transfer(uid, dest, move=True)

    def uid_copy(self, uid: int, dest: str) -> Optional[int]:
        return self._transfer(uid, dest, move=False)

    def _transfer(self, uid, dest, *, move):
        message = self.find(uid)
        if message is None:
            return None
        if move:
            self.folders[self.selected].remove(message)
        self.create_folder(dest)
        new_uid = self._next_uid
        self._next_uid += 1
        self.folders[dest].append(FakeMessage(new_uid, message.raw, message.size))
        self.moved.append((uid, dest))
        return new_uid

    def store_deleted(self, uid: int) -> None:
        m = self.find(uid)
        if m is not None:
            m.flags.add("\\Deleted")

    def uid_expunge(self, uids: list[int]) -> None:
        if "UIDPLUS" not in self.caps:
            raise _imap_error("服务器不支持 UIDPLUS")
        self._expunge(uids)

    def expunge_folder(self) -> None:
        self._expunge((), all_deleted=True)

    def _expunge(self, uids, *, all_deleted=False):
        keep = []
        for message in self.folders.get(self.selected, []):
            if (all_deleted or message.uid in uids) and "\\Deleted" in message.flags:
                self.expunged.append(message.uid)
            else:
                keep.append(message)
        self.folders[self.selected] = keep

    def search_deleted(self) -> list[int]:
        return [m.uid for m in self.folders.get(self.selected, []) if "\\Deleted" in m.flags]

    def quota(self) -> Optional[tuple[int, int]]:
        if "QUOTA" not in self.caps or self.quota_limit is None:
            return None
        return int(self.quota_used or 0), int(self.quota_limit)

    def idle_wait(self, timeout_s: float) -> bool:
        pending, self.idle_pending = self.idle_pending, False
        return pending

    def logout(self) -> None:
        self.logged_in = False


class FakePop3:
    """假 POP3 服务器 + 客户端。``DELE`` 只标记,``quit()`` 返回 ``+OK`` 时才真删(§2.1 表:`QUIT` 正常结束才生效)。"""

    def __init__(self):
        self.messages: list[tuple[str, bytes, Optional[int]]] = []   # (uidl, raw, size)
        self.logged_in = False
        self._marked: set[int] = set()
        self.deleted: list[str] = []                 # 真删掉的 uidl(验收断言用)
        self.raise_on_connect: Optional[Exception] = None
        self.quit_ok = True                          # False = QUIT 未 +OK ⇒ 服务器撤销全部 DELE

    # ---- 造数据
    def add(self, uidl: str, raw: bytes, *, size: Optional[int] = None) -> str:
        self.messages.append((uidl, raw, size))
        return uidl

    def uidls(self) -> list[str]:
        return [u for u, _, _ in self.messages]

    # ---- 协议面
    def connect_login(self) -> None:
        _login(self)
        self._marked = set()

    def stat(self) -> tuple[int, int]:
        return len(self.messages), sum((s if s is not None else len(r)) for _, r, s in self.messages)

    def uidl(self) -> list[tuple[int, str]]:
        return [(i + 1, u) for i, (u, _, _) in enumerate(self.messages)]

    def list_size(self, n: int) -> int:
        uidl, raw, size = self.messages[n - 1]
        return size if size is not None else len(raw)

    def top(self, n: int, lines: int = 0) -> bytes:
        return self.messages[n - 1][1].partition(b"\r\n\r\n")[0]

    def retr(self, n: int) -> bytes:
        return self.messages[n - 1][1]

    def dele(self, n: int) -> None:
        self._marked.add(n)

    def quit(self) -> bool:
        accepted = bool(self.quit_ok)
        if accepted:
            keep = []
            for i, item in enumerate(self.messages, start=1):
                if i in self._marked:
                    self.deleted.append(item[0])
                else:
                    keep.append(item)
            self.messages = keep
        self._marked = set()            # RSET 语义:断线/失败撤销全部 DELE
        self.logged_in = False
        return accepted


class FakeSmtp:
    """假 SMTP。``sent`` 存 ``(from, to[], msg_bytes)``;``fail_times``/``fail_exc`` 造失败。"""

    def __init__(self):
        self.sent: list[tuple[str, list[str], bytes]] = []
        self.logged_in = False
        self.fail_times = 0
        from .backends import SmtpTemporaryError
        self.fail_exc: Exception = SmtpTemporaryError("451 临时故障")
        self.raise_on_connect: Optional[Exception] = None

    def connect_login(self) -> None:
        _login(self)

    def send(self, from_addr: str, to_addrs: list[str], msg_bytes: bytes) -> str:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.fail_exc
        self.sent.append((from_addr, list(to_addrs), msg_bytes))
        return "250 OK"

    def quit(self) -> None:
        self.logged_in = False
