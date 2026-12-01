"""Default guard for Agent and WinAgent test sessions on a shared host."""
from __future__ import annotations

import hashlib
import ipaddress
import ntpath
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import unquote
from weakref import ref, WeakSet

import pytest


class HostOperationBlocked(RuntimeError):
    """The operation was denied before touching the host."""


FILE_EVENTS = {
    "open", "sqlite3.connect", "os.mkdir", "os.remove", "os.rmdir", "os.listdir",
    "os.scandir", "os.chmod", "os.chown", "os.truncate", "os.chdir", "os.utime",
}
PAIR_EVENTS = {"os.rename", "os.link", "os.symlink"}
PROCESS_EVENTS = {"subprocess.Popen", "os.posix_spawn", "os.exec", "os.spawn"}
LOOKUP_EVENTS = {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"}


def _below(path: str, root: str) -> bool:
    return bool(root) and (path == root or path.startswith(root + "/"))


def _win_path(path: str) -> str:
    return ntpath.normpath(path).replace("\\", "/").casefold().removeprefix("//?/")


def _loopback(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _endpoint(address):
    if not isinstance(address, tuple) or len(address) < 2:
        return None
    try:
        host = ipaddress.ip_address(address[0])
    except ValueError:
        return None
    return (host, address[1]) if host.is_loopback else None


class HostIsolation:
    def __init__(self):
        self.enabled = False
        self.hook_installed = False
        self.nodeid = None
        self.lock = threading.Lock()
        self.violations = []
        self.listeners = WeakSet()
        self.bind = socket.socket.bind
        self.getaddrinfo = socket.getaddrinfo
        self.wrap_socket = ssl.SSLContext.wrap_socket
        self.fake_commands = {}
        self.python_scripts = {}
        self.fixture_binds = {}
        self.windows_roots = tuple(_win_path(path) for path in (
            r"C:\ProgramData", os.environ.get("ProgramData", r"C:\ProgramData"),
        ))
        self.interpreters = {os.path.normcase(os.path.realpath(path)) for path in (
            sys.executable, sys._base_executable, "/usr/bin/python3",
        ) if path and os.path.isfile(path)}

    def _blocked(self, description: str):
        with self.lock:
            self.violations.append((self.nodeid, description))
        raise HostOperationBlocked(f"[宿主隔离] {description}")

    def _protected_path(self, value) -> bool:
        if not isinstance(value, (str, bytes, os.PathLike)):
            return False
        path = os.fsdecode(value)
        if path.startswith("file:"):
            path = unquote(path[5:].partition("?")[0])
        windows = _win_path(path)
        if any(_below(windows, root) for root in self.windows_roots) or windows.startswith("//./pipe/qtrade"):
            return True
        if os.name == "nt":
            resolved = _win_path(os.path.realpath(path))
            return any(_below(resolved, root) for root in self.windows_roots)
        resolved = os.path.realpath(path)
        return (_below(resolved, "/var/lib/qtrade")
                or _below(resolved.casefold(), "/mnt/c/programdata"))

    def _allowed_executable(self, executable) -> bool:
        path = os.fsdecode(executable) if executable else ""
        selected = shutil.which(path) if path and not os.path.isabs(path) else path
        if not selected:
            return False
        resolved = os.path.normcase(os.path.realpath(selected))
        if resolved in self.interpreters:
            return True
        with self.lock:
            expected = self.fake_commands.get((self.nodeid, resolved))
        return (expected is not None and os.path.isabs(path) and not os.path.islink(path)
                and self._unchanged_fixture(Path(resolved), expected))

    @staticmethod
    def _unchanged_fixture(path, expected) -> bool:
        try:
            return not path.is_symlink() and hashlib.sha256(path.read_bytes()).digest() == expected
        except OSError:
            return False

    @pytest.fixture
    def allow_synthetic_command(self, tmp_path, request):
        """Admit only this test's exact fixture executable and frozen bytes."""
        allowed = []

        def add(path):
            fixture = Path(path)
            resolved = fixture.resolve(strict=True)
            if fixture.is_symlink() or not resolved.is_file() or resolved.parent != tmp_path.resolve():
                raise ValueError("合成程序必须是本用例临时目录内直接创建的普通文件")
            key = request.node.nodeid, os.path.normcase(str(resolved))
            self.fake_commands[key] = hashlib.sha256(resolved.read_bytes()).digest()
            allowed.append(key)

        yield add
        with self.lock:
            for key in allowed:
                self.fake_commands.pop(key, None)

    @pytest.fixture
    def allow_synthetic_python_script(self, tmp_path, request):
        """Freeze the exact command and contents of a test-owned Python script."""
        def add(path):
            path = Path(path)
            script = path.resolve(strict=True)
            if (path.is_symlink() or not script.is_file() or script.suffix != ".py"
                    or script.parent != tmp_path.resolve()):
                raise ValueError("合成脚本必须是本用例临时目录内的普通 Python 文件")
            argv = (sys.executable, "-I", "-S", "-B", str(script))
            digest = hashlib.sha256(script.read_bytes()).digest()
            with self.lock:
                self.python_scripts[request.node.nodeid] = argv, script, digest
            return list(argv)

        yield add
        with self.lock:
            self.python_scripts.pop(request.node.nodeid, None)

    def _allowed_process(self, event, args) -> bool:
        executable = args[1] if event == "os.spawn" else args[0]
        with self.lock:
            permit = self.python_scripts.get(self.nodeid)
        if permit is None:
            return self._allowed_executable(executable)
        if event != "subprocess.Popen":
            return False
        argv, script, expected = permit
        command, cwd, env = args[1:]
        if env is not None or not cwd or Path(cwd).resolve() != script.parent:
            return False
        if isinstance(command, str):
            # Windows supplies the serialized argv to CreateProcess, normally with executable=None.
            exact = command == subprocess.list2cmdline(argv) and executable in (None, argv[0])
        else:
            exact = executable == argv[0] and tuple(command) == argv
        return exact and self._unchanged_fixture(script, expected)

    def _owned_endpoint(self, address) -> bool:
        endpoint = _endpoint(address)
        if endpoint is None:
            return False
        with self.lock:
            listeners = tuple(self.listeners)
        for listener in listeners:
            try:
                if _endpoint(listener.getsockname()) == endpoint:
                    return True
            except OSError:
                continue
        return False

    @pytest.fixture
    def allow_synthetic_bind(self, request):
        """Permit this case to bind one loopback alias on an owned temporary port."""
        allowed = []

        def add(listener, host):
            anchor = _endpoint(listener.getsockname())
            if anchor is None or not anchor[1] or listener not in self.listeners:
                raise ValueError("合成端口须由测试进程先绑定并保留原 socket")
            target = _endpoint((host, anchor[1]))
            if target is None or target[0].version != anchor[0].version:
                raise ValueError("临时端口只允许同地址族的回环绑定")
            key = request.node.nodeid, target
            with self.lock:
                self.fixture_binds[key] = ref(listener), anchor
            allowed.append(key)

        yield add
        with self.lock:
            for key in allowed:
                self.fixture_binds.pop(key, None)

    def _allowed_bind(self, address) -> bool:
        target = _endpoint(address)
        if target is None:
            return False
        if target[1] == 0:
            return True
        with self.lock:
            permit = self.fixture_binds.get((self.nodeid, target))
        if permit is None:
            return False
        owner, anchor = permit
        listener = owner()
        try:
            return listener is not None and _endpoint(listener.getsockname()) == anchor
        except OSError:
            return False

    def audit(self, event, args):
        if not self.enabled:
            return
        if event in PROCESS_EVENTS:
            if not self._allowed_process(event, args):
                self._blocked(f"禁止宿主子进程 {event}")
        elif event == "os.system":
            self._blocked("禁止宿主 shell")
        elif event == "socket.bind":
            if not self._allowed_bind(args[1]):
                self._blocked("只允许本用例绑定临时回环端口")
        elif event in {"socket.connect", "socket.sendto", "socket.sendmsg"}:
            if not self._owned_endpoint(args[1]):
                self._blocked("禁止连接宿主或外部网络端口")
        elif event in LOOKUP_EVENTS:
            host = args[0][0] if event == "socket.getnameinfo" else args[0]
            if host is not None and not _loopback(host):
                self._blocked("禁止 DNS 或宿主网络查询")
        elif event in FILE_EVENTS:
            if self._protected_path(args[0]):
                self._blocked(f"禁止访问宿主运行目录或命名管道 {event}")
        elif event in PAIR_EVENTS:
            if any(self._protected_path(path) for path in args[:2]):
                self._blocked(f"禁止改动宿主运行目录 {event}")

    def start(self):
        if not self.hook_installed:
            sys.addaudithook(self.audit)
            self.hook_installed = True
        self.enabled = True
        original = self.bind
        isolated = self
        wrap_original = self.wrap_socket
        resolve_original = self.getaddrinfo

        def bind(sock, address):
            original(sock, address)
            with isolated.lock:
                isolated.listeners.add(sock)

        def wrap_socket(context, sock, *args, **kwargs):
            with isolated.lock:
                owned = sock in isolated.listeners
            wrapped = wrap_original(context, sock, *args, **kwargs)
            if owned:
                with isolated.lock:
                    isolated.listeners.add(wrapped)
            return wrapped

        def getaddrinfo(host, port, *args, **kwargs):
            results = resolve_original(host, port, *args, **kwargs)
            if host in ("localhost", b"localhost"):
                # A TLS fixture bound only to IPv4 must not try the same
                # ephemeral port on an unrelated IPv6 listener.
                selected = [row for row in results if isolated._owned_endpoint(row[4])]
                return selected or results
            return results

        socket.socket.bind = bind
        ssl.SSLContext.wrap_socket = wrap_socket
        socket.getaddrinfo = getaddrinfo

    def _report(self, report, nodeid):
        with self.lock:
            blocked = [reason for owner, reason in self.violations if owner == nodeid]
            self.violations = [(owner, reason) for owner, reason in self.violations if owner != nodeid]
        if blocked:
            report.outcome = "failed"
            report.longrepr = f"[宿主隔离] {nodeid}\n" + "\n".join(blocked)

    @pytest.hookimpl(wrapper=True)
    def pytest_make_collect_report(self, collector):
        previous, self.nodeid = self.nodeid, f"collect:{collector.nodeid}"
        try:
            report = yield
            self._report(report, self.nodeid)
            return report
        finally:
            self.nodeid = previous

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item, nextitem):
        self.nodeid = item.nodeid
        try:
            return (yield)
        finally:
            self.nodeid = None

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item, call):
        report = yield
        self._report(report, item.nodeid)
        return report

    def pytest_sessionfinish(self, session, exitstatus):
        if self.violations and not session.exitstatus:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(self, terminalreporter):
        for nodeid, reason in self.violations:
            terminalreporter.write_line(f"[宿主隔离] {nodeid or '用例之间'} {reason}", red=True)

    def pytest_unconfigure(self, config):
        self.enabled = False
        socket.socket.bind = self.bind
        ssl.SSLContext.wrap_socket = self.wrap_socket
        socket.getaddrinfo = self.getaddrinfo


def register(config) -> None:
    name = "qtrade-default-host-isolation"
    if config.pluginmanager.has_plugin(name):
        return
    isolation = HostIsolation()
    config.pluginmanager.register(isolation, name)
    isolation.start()
