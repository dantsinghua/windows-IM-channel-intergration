"""容器 / adb 执行后端 —— 协议 + 真实 CLI 实现 + 可编程假实现。

真实后端只包 ``docker`` / ``adb`` 命令行(无 SDK 依赖);容器里跑测试一律注入假后端,**绝不在开发容器里碰真 docker / adb**。
adb 协议新增 ``kill_server`` / ``reconnect_all``(R6-111 自愈):仅在 H06 streak≥3 的自愈路径调用,
受 ``auto_recover`` 与每小时上限约束;普通单账号问题仍只 disconnect+connect,不 kill-server。
"""
from __future__ import annotations
import asyncio
import contextlib
import json
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from .adb_backend import AdbBackend, AdbShellResult, FakeAdb


@dataclass
class ContainerSpec:
    name: str
    image: str
    ports: dict[int, int]                        # host_port → container_port,一律绑 127.0.0.1
    volumes: dict[str, str]                      # host_dir → container_dir
    mem_limit_mb: int
    props: dict[str, str] = field(default_factory=dict)     # redroid 启动参数(ro.product.* / ro.serialno …)
    mac: Optional[str] = None
    env: dict[str, str] = field(default_factory=dict)
    privileged: bool = True


@dataclass
class ContainerInfo:
    id: str
    name: str
    running: bool
    exit_code: Optional[int] = None
    oom_killed: bool = False
    started_ms: Optional[int] = None
    account_env: Optional[str] = None


def docker_run_argv(spec: ContainerSpec) -> list[str]:
    """``docker run`` 参数(02 §2.2.4):必带 ``--ulimit core=0``(§2.8.8 L1);端口只绑 127.0.0.1;``restart=no``(H04 由 Agent 自己退避重拉)。"""
    argv = ["docker", "run", "--pull=never", "-d", "--name", spec.name, "--restart", "no", "--ulimit", "core=0", "--memory", f"{spec.mem_limit_mb}m"]
    if spec.privileged:
        argv.append("--privileged")
    if spec.mac:
        argv += ["--mac-address", spec.mac]
    for host_port, cport in sorted(spec.ports.items()):
        argv += ["-p", f"127.0.0.1:{host_port}:{cport}"]
    for host_dir, cdir in sorted(spec.volumes.items()):
        argv += ["-v", f"{host_dir}:{cdir}"]
    for k, v in sorted(spec.env.items()):
        argv += ["-e", f"{k}={v}"]
    argv.append(spec.image)
    for k, v in sorted(spec.props.items()):          # redroid 以 androidboot.* 形式接收 ro.* 覆盖
        argv.append(f"{k}={v}")
    return argv


class ContainerBackend(Protocol):
    async def create(self, spec: ContainerSpec) -> str: ...
    async def start(self, name: str) -> None: ...
    async def stop(self, name: str, *, timeout_s: int) -> None: ...
    async def remove(self, name: str, *, volumes: bool) -> None: ...
    async def inspect(self, name: str) -> Optional[ContainerInfo]: ...
    async def exec(self, name: str, cmd: str) -> str: ...
    async def ping(self) -> bool: ...

# ---------------------------------------------------------------------- 真实 CLI 实现(真机用;本仓库测试不执行)
async def _run(argv: list[str], *, timeout_s: float = 30) -> tuple[int, str]:
    def go() -> tuple[int, str]:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    return await asyncio.to_thread(go)


async def _run_cancellable(argv: list[str], *, timeout_s: float = 30) -> tuple[int, str]:
    """取消/超时终止并回收本次 CLI 子进程；不能撤销 Android 已原子完成的安装。"""
    process = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    output = asyncio.create_task(process.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(output), timeout_s)
        return process.returncode, (stdout + stderr).decode("utf-8", errors="replace")
    except BaseException:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
        try:
            await asyncio.wait_for(asyncio.shield(output), 5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            while not output.done():
                try:
                    await asyncio.shield(output)
                except asyncio.CancelledError:
                    continue
        raise


class DockerCliBackend:
    def __init__(self, docker_bin: str = "docker"):
        self._bin = docker_bin

    async def create(self, spec: ContainerSpec) -> str:
        argv = docker_run_argv(spec)
        argv[0] = self._bin
        rc, out = await _run(argv, timeout_s=120)
        if rc != 0:
            raise RuntimeError(f"docker run 失败 rc={rc}: {out.strip()[:500]}")
        return out.strip().splitlines()[-1]

    async def start(self, name: str) -> None:
        rc, out = await _run([self._bin, "start", name], timeout_s=60)
        if rc != 0:
            raise RuntimeError(f"docker start 失败: {out.strip()[:500]}")

    async def stop(self, name: str, *, timeout_s: int) -> None:
        await _run([self._bin, "stop", "-t", str(timeout_s), name], timeout_s=timeout_s + 30)

    async def remove(self, name: str, *, volumes: bool) -> None:
        argv = [self._bin, "rm", "-f"] + (["-v"] if volumes else []) + [name]
        await _run(argv, timeout_s=60)

    async def inspect(self, name: str) -> Optional[ContainerInfo]:
        rc, out = await _run([self._bin, "inspect", "-f", "{{json .}}", name], timeout_s=10)
        if rc != 0:
            return None
        try:
            d = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None
        st = d.get("State") or {}
        account_env = next((entry.partition("=")[2] for entry in (d.get("Config") or {}).get("Env", []) or []
                            if isinstance(entry, str) and entry.startswith("ACCOUNT=")), None)
        return ContainerInfo(id=d.get("Id", "")[:12], name=str(d.get("Name") or name).lstrip("/"),
                             running=bool(st.get("Running")), exit_code=st.get("ExitCode"),
                             oom_killed=bool(st.get("OOMKilled")), account_env=account_env)

    async def exec(self, name: str, cmd: str) -> str:
        _rc, out = await _run([self._bin, "exec", name, "sh", "-c", cmd], timeout_s=60)
        return out

    async def logs(self, name: str, *, tail: int = 400) -> str:
        _rc, out = await _run([self._bin, "logs", "--tail", str(tail), name], timeout_s=20)
        return out

    async def ping(self) -> bool:
        rc, _ = await _run([self._bin, "info"], timeout_s=5)
        return rc == 0


class AdbRecoveryError(RuntimeError):
    def __init__(self, reason: str, returncode: int | None = None):
        self.reason = reason
        self.returncode = returncode
        super().__init__(reason)


class AdbCliBackend:
    """宿主 adb server 固定 127.0.0.1:16000(04 §2.7.4);每条命令都 ``-s <serial>``,只动本账号那一条连接。"""

    def __init__(self, adb_bin: str = "adb", server_port: int = 16000):
        self._base = [adb_bin, "-P", str(server_port)]

    async def connect(self, serial: str) -> bool:
        _rc, out = await _run(self._base + ["connect", serial], timeout_s=10)
        return "connected" in out

    async def disconnect(self, serial: str) -> None:
        await _run(self._base + ["disconnect", serial], timeout_s=10)

    async def root(self, serial: str) -> None:
        await _run(self._base + ["-s", serial, "root"], timeout_s=15)

    async def shell(self, serial: str, cmd: str) -> str:
        _rc, out = await _run(self._base + ["-s", serial, "shell", cmd], timeout_s=30)
        return out

    async def shell_result(self, serial: str, cmd: str, *, timeout_s: float) -> AdbShellResult:
        """保留 Android shell 退出码；超时/取消只回收本次有所有权的 adb CLI。"""
        rc, out = await _run_cancellable(self._base + ["-s", serial, "shell", cmd], timeout_s=timeout_s)
        return AdbShellResult(rc, out)

    async def devices(self) -> dict[str, str]:
        _rc, out = await _run(self._base + ["devices", "-l"], timeout_s=10)
        fields = (line.split() for line in out.splitlines()[1:])
        return {parts[0]: parts[1] for parts in fields if len(parts) >= 2}

    async def forward_remove(self, serial: str, local: str) -> None:
        await _run(self._base + ["-s", serial, "forward", "--remove", local], timeout_s=10)

    async def package_installed(self, serial: str, package: str) -> bool:
        if re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package) is None:
            raise ValueError("非法 Android 包名")
        rc, out = await _run_cancellable(self._base + ["-s", serial, "shell", "pm", "list", "packages", package])
        if rc != 0:
            raise RuntimeError(f"查询 Android 包失败 rc={rc}")
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        if any(not line.startswith("package:") for line in lines):
            raise RuntimeError("查询 Android 包返回异常")
        return f"package:{package}" in lines

    async def install(self, serial: str, apk_path: str, *, expected_package: str) -> None:
        # 无 -r/-d：只装缺失包，拒绝隐式替换或降级已有应用。
        rc, out = await _run_cancellable(self._base + ["-s", serial, "install", str(apk_path)], timeout_s=300)
        lines = [line.strip() for line in out.splitlines()]
        if rc != 0 or "Success" not in lines or any(line.lower().startswith(("failure", "error", "adb:")) for line in lines):
            raise RuntimeError(f"Android 包安装失败 rc={rc}")
        if not await self.package_installed(serial, expected_package):
            raise RuntimeError("Android 包安装后仍不存在")

    async def kill_server(self) -> None:
        """Only the managed 16000 daemon may be reset; failures remain failures."""
        if self._base[-2:] != ["-P", "16000"]:
            raise AdbRecoveryError("adb_recovery_port_invalid")
        try:
            rc, _ = await _run_cancellable(self._base + ["kill-server"], timeout_s=10)
        except (asyncio.TimeoutError, subprocess.TimeoutExpired):
            raise AdbRecoveryError("adb_kill_timeout") from None
        if rc != 0:
            raise AdbRecoveryError("adb_kill_failed", rc)

    async def reconnect_all(self, serials: list[str]) -> None:
        """Continue reconnecting other owned serials, but never report partial success as OK."""
        allowed = {"127.0.0.1:" + str(p) for p in range(16001, 16099)}
        if self._base[-2:] != ["-P", "16000"] or any(s not in allowed for s in serials):
            raise AdbRecoveryError("adb_recovery_serial_invalid")
        failed = False
        for serial in dict.fromkeys(serials):
            try:
                rc, out = await _run_cancellable(self._base + ["connect", serial], timeout_s=10)
                if rc != 0 or not any(line.strip() in ("connected to " + serial, "already connected to " + serial) for line in out.splitlines()):
                    failed = True
            except (asyncio.TimeoutError, subprocess.TimeoutExpired, OSError):
                failed = True
        if failed:
            raise AdbRecoveryError("adb_reconnect_failed")

# ---------------------------------------------------------------------- 假实现(开发容器 / 验收用)
@dataclass
class _FakeContainer:
    spec: ContainerSpec
    id: str
    running: bool = False
    exit_code: Optional[int] = None
    oom_killed: bool = False
    files: set[str] = field(default_factory=set)      # 容器内文件(模拟 /data/local/tmp 等)


class FakeContainers:
    """可编程容器后端:记录全部调用 ``calls``;``fail_start`` 可让 start 抛错。"""

    def __init__(self):
        self.containers: dict[str, _FakeContainer] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_start: set[str] = set()
        self.dockerd_ok = True
        self._n = 0

    async def create(self, spec: ContainerSpec) -> str:
        self._n += 1
        cid = f"fake{self._n:04d}"
        self.containers[spec.name] = _FakeContainer(spec, cid)
        self.calls.append(("create", spec.name))
        return cid

    async def start(self, name: str) -> None:
        self.calls.append(("start", name))
        if name in self.fail_start:
            raise RuntimeError("docker start 失败(假后端注入)")
        item = self.containers[name]
        item.running, item.exit_code = True, None

    async def stop(self, name: str, *, timeout_s: int) -> None:
        self.calls.append(("stop", name))
        if c := self.containers.get(name):
            c.running, c.exit_code = False, 0

    async def remove(self, name: str, *, volumes: bool) -> None:
        self.calls.append(("remove", name))
        self.containers.pop(name, None)

    async def inspect(self, name: str) -> Optional[ContainerInfo]:
        self.calls.append(("inspect", name))
        c = self.containers.get(name)
        return ContainerInfo(c.id, name, c.running, c.exit_code, c.oom_killed,
                             account_env=c.spec.env.get("ACCOUNT")) if c else None

    async def exec(self, name: str, cmd: str) -> str:
        self.calls.append(("exec", f"{name}: {cmd}"))
        return ""

    async def ping(self) -> bool:
        return self.dockerd_ok
