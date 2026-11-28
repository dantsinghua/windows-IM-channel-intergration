from __future__ import annotations
import asyncio
import shlex
from dataclasses import dataclass
from typing import Any, Protocol

class AdbBackend(Protocol):
    async def connect(self, serial: str) -> bool: ...
    async def disconnect(self, serial: str) -> None: ...
    async def root(self, serial: str) -> None: ...
    async def shell(self, serial: str, cmd: str) -> str: ...
    async def shell_result(self, serial: str, cmd: str, *, timeout_s: float) -> AdbShellResult: ...
    async def devices(self) -> dict[str, str]: ...             # serial → device|offline|unauthorized
    async def forward_remove(self, serial: str, local: str) -> None: ...
    async def package_installed(self, serial: str, package: str) -> bool: ...
    async def install(self, serial: str, apk_path: str, *, expected_package: str) -> None: ...
    async def kill_server(self) -> None: ...                      # R6-111 自愈:H06 streak≥3 路径专用
    async def reconnect_all(self, serials: list[str]) -> None: ...  # kill_server 后重连全部企点 serial

@dataclass(frozen=True)
class AdbShellResult:
    returncode: int
    output: str

class FakeAdb:
    """可编程 adb:``whoami_after_root``(root 后 whoami 回什么)、``boot_completed``(getprop 回什么)、``connected`` 集合;记录 ``calls``。
    没有 kill-server 方法 —— 调不到就是设计。"""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.whoami_after_root: dict[str, str] = {}      # serial → "root" | "shell"
        self.boot_completed: dict[str, str] = {}         # serial → "1" | "0"
        self.connected: set[str] = set()
        self.state: dict[str, str] = {}                  # serial → device|offline
        self.tmp_files: dict[str, set[str]] = {}         # serial → 容器内 /data/local/tmp 文件
        self._rooted: set[str] = set()
        # 既有夹具明确假设两包已装;全新 Android 测试按 serial 显式放入空集合。
        self.installed_packages_by_serial: dict[str, set[str]] = {}
        self.package_query_calls: list[tuple[str, str]] = []
        self.package_query_results: dict[tuple[str, str], list[Any]] = {}
        self.package_query_errors: dict[tuple[str, str], Exception] = {}
        self.install_calls: list[tuple[str, str, str]] = []
        self.install_errors: dict[tuple[str, str], Exception] = {}
        self.install_missing_packages: set[tuple[str, str]] = set()
        self.install_gates: dict[tuple[str, str], asyncio.Event] = {}
        self.install_started = asyncio.Event()
        self.active_installs: set[tuple[str, str]] = set()
        self.cancelled_installs: list[tuple[str, str]] = []
        # Android 网络探测专用脚本；键为 (serial, "dns"|"tcp")。
        self.shell_result_calls: list[tuple[str, str, float]] = []
        self.shell_result_results: dict[tuple[str, str], list[Any]] = {}
        self.shell_result_gates: dict[tuple[str, str], asyncio.Event] = {}
        self.shell_result_started = asyncio.Event()
        self.active_shell_results: set[tuple[str, str]] = set()
        self.cancelled_shell_results: list[tuple[str, str]] = []

    def _packages(self, serial):
        return self.installed_packages_by_serial.setdefault(serial, {"com.tencent.qidian", "com.android.adbkeyboard"})

    async def package_installed(self, serial: str, package: str) -> bool:
        key = serial, package
        self.package_query_calls.append(key)
        if key in self.package_query_errors:
            raise self.package_query_errors[key]
        if results := self.package_query_results.get(key):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return bool(result)
        return package in self._packages(serial)

    async def install(self, serial: str, apk_path: str, *, expected_package: str) -> None:
        key = (serial, expected_package)
        self.install_calls.append((serial, str(apk_path), expected_package))
        self.active_installs.add(key)
        self.install_started.set()
        try:
            if (gate := self.install_gates.get(key)) is not None:
                await gate.wait()
            if key in self.install_errors:
                raise self.install_errors[key]
            packages = self._packages(serial)
            if key not in self.install_missing_packages:
                packages.add(expected_package)
            if not await self.package_installed(serial, expected_package):
                raise RuntimeError(f"installed package missing: {expected_package}")
        except asyncio.CancelledError:
            self.cancelled_installs.append(key)
            raise
        finally:
            self.active_installs.discard(key)

    async def connect(self, serial: str) -> bool:
        self.calls.append(("connect", serial))
        self.connected.add(serial)
        self.state[serial] = "device"
        return True

    async def kill_server(self) -> None:
        """R6-111 自愈:清空所有连接与状态(模拟 server 重启)。"""
        self.calls.append(("kill_server", ""))
        self.connected.clear()
        self.state.clear()

    async def reconnect_all(self, serials: list[str]) -> None:
        """kill_server 后依次重连全部 serial(模拟 server 重启后恢复)。"""
        self.calls.append(("reconnect_all", ",".join(serials)))
        for s in serials:
            self.connected.add(s)
            self.state[s] = "device"

    async def disconnect(self, serial: str) -> None:
        self.calls.append(("disconnect", serial))
        self.connected.discard(serial)
        self.state.pop(serial, None)

    async def root(self, serial: str) -> None:
        self.calls.append(("root", serial))
        self._rooted.add(serial)
        self.state[serial] = "offline"          # 提权后设备常卡 offline(06 §2.9.5)

    async def shell(self, serial: str, cmd: str) -> str:
        self.calls.append(("shell", f"{serial}: {cmd}"))
        if cmd.strip() == "whoami":
            if serial in self._rooted:
                return self.whoami_after_root.get(serial, "root") + "\n"
            return "shell\n"
        if cmd.startswith("getprop sys.boot_completed"):
            return self.boot_completed.get(serial, "1") + "\n"
        if cmd.startswith("rm -rf /data/local/tmp"):
            self.tmp_files.pop(serial, None)
            return ""
        if cmd.startswith("stop adbd"):
            self.state[serial] = "offline"      # 容器内重启 adbd ⇒ 短暂 offline
            return ""
        if cmd.startswith(("ime list", "settings get secure default_input_method")):
            return "com.android.adbkeyboard/.AdbIME\n"
        if cmd.startswith("uiautomator dump"):
            return ('<hierarchy><node resource-id="com.tencent.qidian:id/account" bounds="[0,0][100,40]" />'
                    '<node resource-id="com.tencent.qidian:id/password" bounds="[0,50][100,90]" />'
                    '<node resource-id="com.tencent.qidian:id/login" bounds="[0,100][100,140]" /></hierarchy>')
        return ""

    async def shell_result(self, serial: str, cmd: str, *, timeout_s: float) -> AdbShellResult:
        stage = "dns" if "ping" in shlex.split(cmd) else "tcp"
        key = (serial, stage)
        self.shell_result_calls.append((serial, cmd, timeout_s))
        self.calls.append(("shell_result", f"{serial}: {cmd}"))
        self.active_shell_results.add(key)
        self.shell_result_started.set()
        try:
            if (gate := self.shell_result_gates.get(key)) is not None:
                await gate.wait()
            if results := self.shell_result_results.get(key):
                result = results.pop(0)
                if isinstance(result, BaseException):
                    raise result
                return result
            if stage == "dns":
                host = shlex.split(cmd)[-1]
                return AdbShellResult(1, f"PING {host} (192.0.2.10) 56(84) bytes of data.\n"
                                         "1 packets transmitted, 0 received, 100% packet loss\n")
            return AdbShellResult(0, "")
        except asyncio.CancelledError:
            self.cancelled_shell_results.append(key)
            raise
        finally:
            self.active_shell_results.discard(key)

    async def devices(self) -> dict[str, str]:
        self.calls.append(("devices", ""))
        return dict(self.state)

    async def forward_remove(self, serial: str, local: str) -> None:
        self.calls.append(("forward_remove", f"{serial}: {local}"))

    # 便于断言
    def shell_cmds(self, serial: str) -> list[str]:
        return [c.split(": ", 1)[1] for k, c in self.calls if k == "shell" and c.startswith(serial + ": ")]

    def has_call(self, kind: str) -> bool:
        return any(k == kind for k, _ in self.calls)

    @staticmethod
    def quote(s: str) -> str:
        return shlex.quote(s)
