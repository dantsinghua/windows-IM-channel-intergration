"""Windows process boundary for cleanup tickets; no process-name discovery."""
from __future__ import annotations

import hashlib
import json
import ntpath
import os

from . import narrator


def chatlog_identity(handle, *, allowed_exe: str, expected_sha256: str | None = None):
    """Attach this live process's working-directory acquisition record to identity."""
    import psutil
    base = narrator.identity(handle)
    if base["exe"] != ntpath.normcase(ntpath.abspath(allowed_exe)):
        raise PermissionError("Chatlog executable is not an allowed asset")
    process = psutil.Process(base["pid"])
    work_dir = ntpath.normcase(ntpath.abspath(process.cwd()))
    with open(os.path.join(work_dir, "chatlog-process.json"), encoding="utf-8") as stream:
        record = json.load(stream)
    args = process.cmdline()
    if (record.get("pid") != base["pid"] or record.get("created") != process.create_time()
            or ntpath.normcase(record.get("exe", "")) != base["exe"]
            or ntpath.normcase(record.get("work_dir", "")) != work_dir
            or record.get("mode") not in ("key", "server") or len(args) < 2
            or args[1] != record["mode"] or not record.get("operation_id")):
        raise PermissionError("Chatlog acquisition record does not match the live process")
    with open(allowed_exe, "rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise PermissionError("Chatlog asset changed")
    if narrator.identity(handle) != base:
        raise PermissionError("Process identity changed during asset verification")
    return {**base, "resource_id": record["operation_id"], "work_dir": work_dir,
            "sha256": digest, "mode": record["mode"]}


class WinCleanupNative:
    def __init__(self, *, user_exe: str, chatlog_exe: str):
        self.user_exe = ntpath.normcase(ntpath.abspath(user_exe))
        self.chatlog_exe = ntpath.normcase(ntpath.abspath(chatlog_exe))
        self._chatlog_sha256 = None

    def peer_identity(self, conn):
        # WinPipeConn asks the kernel for the connected peer PID, then queries
        # its process token. HELLO and request-body identity are never used.
        owner = conn.peer_process_identity
        if not owner or owner["exe"] != self.user_exe:
            raise PermissionError("Cleanup peer is not the installed user agent")
        return dict(owner)

    def open_process(self, pid):
        import win32api
        if type(pid) is not int or pid <= 0:
            raise PermissionError("Invalid cleanup PID")
        try:
            return win32api.OpenProcess(0x1000 | 0x0001 | 0x00100000, False, pid)
        except Exception as exc:
            code = getattr(exc, "winerror", None)
            if code is None and exc.args:
                code = exc.args[0]
            if code == 87:  # Valid positive PID no longer names a process.
                raise ProcessLookupError(pid) from exc
            raise  # AccessDenied and other unknown outcomes are not exit proof.

    def identity(self, handle):
        identity = narrator.identity(handle)
        if identity["exe"] == ntpath.normcase(narrator.executable()):
            return identity
        if identity["exe"] != self.chatlog_exe:
            raise PermissionError("Cleanup executable is not allowlisted")
        if self._chatlog_sha256 is None:
            with open(self.chatlog_exe, "rb") as stream:
                self._chatlog_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        return chatlog_identity(handle, allowed_exe=self.chatlog_exe, expected_sha256=self._chatlog_sha256)

    def terminate(self, handle):
        import win32api
        win32api.TerminateProcess(handle, 0)

    def wait_exit(self, handle, timeout_s):
        import win32event
        return win32event.WaitForSingleObject(handle, max(0, int(timeout_s * 1000))) == win32event.WAIT_OBJECT_0

    def close(self, handle):
        handle.Close()
