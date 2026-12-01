"""``qtrade-winagent-svc.exe`` 入口 —— 服务 ``QTradeWinAgent``(LocalSystem,``delayed-auto``;02 §2.4,C-02)。

装配顺序:配置 → 日志 → ``winagent.db`` → 后端(全 ``Win*``)→ 模块 → 管道枢纽 → FastAPI → uvicorn。

- **监听集合**由 ``netprobe.desired_listen()`` 算(``{127.0.0.1} ∪ vEthernet (WSL) IPv4``,**不绑 0.0.0.0**);
  子网变化时 H16 自愈:关旧 listener → 在新地址 listen → 刷防火墙 → 写 ``host.json`` → ``WSL_SUBNET_CHANGED``。
- ``ws="websockets"``(与 Agent 侧同,02 §2.4「同样 ws=websockets」),**不许 auto**。
- 后台周期任务:10s 采样 / 60s 慢采样 + net_state / 整分整点降采样 / 10min H14·H20·H21 / **每日 03:00 保留期清理**(R3-20)。
- ``--dev`` 用假后端起一份本机实例(**仅开发**;不碰真防火墙/电源/注册表/微信)。
"""
from __future__ import annotations
import argparse
from functools import wraps
import asyncio
import logging
import ntpath
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from . import __version__
from .alerts import AlertBuffer
from .audit import Audit
from .config import WinAgentConfig, load as load_cfg
from .console_pipe import ConsoleTokenPipe
from .db import Db
from .errors import WaError
from .installer_ops import InstallerOps
from .logfmt import WaFormatter, get_logger
from .monitor import DiskTarget, Monitor
from .netprobe import NetProbe
from .pipe import PipeHub
from .power import Power
from .svc import SvcDeps, Tokens, build_app
from .vault import Vault
from .wechat import WeChatHostsBlock, WeChatStore
from .startup import DEFAULT_ROOT, configure_logging, contain, expand_path, log, read_toml, validate_install_sid
from .startup import expand as _shared_expand, setup_logging as _shared_setup_logging
from .service_listeners import LOOPBACK, Listeners, align_listen, bind_listener


@wraps(_shared_expand, assigned=("__doc__",))
def expand(path: str, root: str) -> str:
    return expand_path(path, root, contain)


@wraps(_shared_setup_logging, assigned=("__doc__",))
def setup_logging(level: str, log_dir: Optional[str]) -> None:
    return configure_logging(level, log_dir, WaFormatter)


def build_real_deps(cfg: WinAgentConfig, *, root: str, install_user_sid: str, fake: bool = False) -> SvcDeps:
    """真机用 ``Win*``;``fake=True``(``--dev`` 与测试)用 ``fakes.py``。两条路径**装配代码完全相同**。

    🔴 ``fake=True`` 时**所有写入落点一律重基到 ``root`` 下**(``place = contain``):``winagent.db`` /
    vault(``entropy.bin``+``blobs``)/ 内核落盘目录 / ``.wslconfig`` 备份目录。README §3 说 ``--dev``
    「不动任何真系统状态」,那就不能只靠「Linux 上 ``%ProgramData%`` 展不开」的巧合——真 Windows 上它展得开,
    这三个目录会直接写进生产的 ``C:\\ProgramData\\QTrade\\``。``monitor`` 的 ``disks`` 是**只读**受检目标,
    按定义不算落点,仍走生产语义的 ``expand``。
    """
    place = contain if fake else expand                                 # 自包含开关:显式,不依赖变量展不展得开
    db = Db(os.path.join(root, "winagent.db")).open()
    audit = Audit(db)
    alerts = AlertBuffer(cfg.alert)
    if fake:
        from .fakes import (FakeCrypto, FakeFirewall, FakeHosts, FakeNet, FakePipeBackend, FakePower, FakeProbe,
                            FakeSys, FakeWsl)
        crypto, sysb, netb, fwb, pwrb, probeb, pipeb = (FakeCrypto(), FakeSys(), FakeNet(), FakeFirewall(),
                                                        FakePower(), FakeProbe(), FakePipeBackend())
        hostsb: Any = FakeHosts()
    else:
        from .win.dpapi import WinCrypto
        from .win.firewall import WinFirewall
        from .win.hosts import WinHosts
        from .win.netinfo import WinNet
        from .win.pipes import WinPipeBackend
        from .win.power import WinPower
        from .win.probe import WinProbe
        from .win.sysinfo import WinSys
        crypto = WinCrypto(scope=cfg.vault.dpapi_scope)
        sysb, netb, fwb = WinSys(), WinNet(), WinFirewall()
        pwrb, probeb = WinPower(), WinProbe()
        pipeb = WinPipeBackend(max_frame_kb=cfg.ipc.max_frame_kb)
        hostsb = WinHosts(backup_dir=expand(cfg.wechat.hosts_backup_dir, root),
                          backup_keep=cfg.wechat.hosts_backup_keep)
    vault = Vault(db, crypto, cfg.vault, root=place(cfg.vault.dir, root), audit=audit)
    # LocalSystem's LOCALAPPDATA and a developer's D: drive are not the
    # installing user's WSL or WeChat volumes. Those require user-side facts.
    disks = [DiskTarget("programdata", os.path.dirname(os.path.abspath(root)))]
    monitor = Monitor(db, sysb, alerts, cfg.monitor, probe=probeb, disks=disks)
    svc_exe = os.path.join(root, "app", "qtrade-winagent-svc.exe")
    hub = PipeHub(pipeb, cfg.ipc, pipe_name=cfg.api.pipe_user, install_user_sid=install_user_sid,
                  version=__version__, alerts=alerts, audit=audit)

    async def guest_ip() -> Optional[dict[str, Any]]:
        if not hub.user_agent_online:
            return None
        result = await hub.call("wsl.network", {}, timeout_s=5)
        return result if isinstance(result, dict) else None

    netprobe = NetProbe(db, netb, fwb, probeb, cfg.net, cfg.probe, alerts,
                       svc_exe=svc_exe, port=cfg.api.port, guest_ip_provider=guest_ip)
    installer = InstallerOps(db, kernel_dir=place(cfg.wsl.kernel_dir, root),
                             wsl_backup_dir=place(cfg.wsl.backup_dir, root), package_version=__version__,
                             crypto=crypto, audit=audit, hub=hub)
    narrator_killer = None
    cleanup_native = None
    if not fake:
        from .win.wechat import WinWeChat
        from .win.cleanup import WinCleanupNative
        cleanup_native = WinCleanupNative(user_exe=os.path.join(root, "app", "qtrade-winagent-user.exe"),
                                         chatlog_exe=os.path.join(place(cfg.wechat.chatlog_dir, root), "chatlog.exe"))

        def narrator_killer(target: dict[str, Any]) -> bool:
            holder = hub.holder
            if holder is None or holder.user_sid != install_user_sid:
                return False
            owner = getattr(holder.conn, "peer_process_identity", None)
            if (not owner or owner.get("sid") != install_user_sid or owner.get("pid") != holder.pid
                    or not owner.get("session_id")):
                return False
            return WinWeChat.kill_narrator_elevated(target, owner_sid=install_user_sid,
                                                   owner_session_id=owner["session_id"])
    return SvcDeps(cfg=cfg, db=db, audit=audit, vault=vault, monitor=monitor, netprobe=netprobe,
                   power=Power(db, pwrb, sysb, cfg.wechat, audit=audit), hub=hub,
                   wechat_store=WeChatStore(db), hosts_block=WeChatHostsBlock(hostsb, cfg.wechat, cfg.probe),
                   installer=installer, alerts=alerts, tokens=Tokens(), started_ms=int(time.time() * 1000),
                   narrator_killer=narrator_killer, cleanup_native=cleanup_native)


async def load_tokens(d: SvcDeps) -> None:
    """两把令牌都存 Vault(C-04);首装缺失则生成并写入(``agent_token`` 的明文落盘由 03 安装器做,不在这里)。"""
    for attr, ref in (("agent", d.cfg.api.agent_token_ref), ("console", d.cfg.api.console_token_ref)):
        val = await d.vault.read(ref, trace_id="svc-boot", owner="system")
        if val is None:
            import secrets
            val = secrets.token_urlsafe(32)
            await d.vault.put(ref, val, scope="winagent", owner="system", trace_id="svc-boot")
        setattr(d.tokens, attr, val)


async def periodic(d: SvcDeps, listeners: Optional[Listeners] = None) -> None:
    """后台周期任务(04 §2.2 周期表 + R3-20 每日 03:00 清理)。任一轮抛异常只记日志,不让循环停。"""
    cfg = d.cfg
    next_slow = next_power = next_sweep = 0
    reported: Optional[frozenset[str]] = None
    hint = None
    while True:
        now = int(time.time() * 1000)
        try:
            await asyncio.to_thread(d.monitor.sample_fast)
            await asyncio.to_thread(d.monitor.check_session_locked)
            reported = await align_listen(d, listeners, reported)       # H16 自愈:真的补绑/解绑(评审 B2)
            if now >= next_slow:
                await asyncio.to_thread(d.monitor.sample_slow)
                await asyncio.to_thread(d.monitor.check_disks)
                await sync_temp_volume(d)
                await asyncio.to_thread(d.monitor.check_pending_reboot)
                await asyncio.to_thread(d.monitor.aggregate)
                await d.netprobe.refresh()
                next_slow = now + cfg.monitor.slow_interval_s * 1000
            hint = await sync_host_hint(d, hint)
            if now >= next_power:
                await asyncio.to_thread(d.power.recheck)
                next_power = now + 600_000  # H11: revisit the effective power policy every ten minutes.
            if next_sweep == 0:
                next_sweep = Db.next_sweep_ms(now)
            elif now >= next_sweep:
                deleted = d.db.retention_sweep(monitor=cfg.monitor, probe=cfg.probe, retention=cfg.retention)
                log.info("保留期清理完成", extra={"op": "db.retention", "code": "OK", "kv": {"deleted": deleted}})
                next_sweep = Db.next_sweep_ms(now)
        except Exception:
            log.exception("周期任务一轮失败")
        await asyncio.sleep(cfg.monitor.sample_interval_s)


@dataclass(frozen=True)
class HostHintLease:
    holder: object | None
    adapter: tuple[object, ...] | None
    facts: dict[str, Any]
    expires: float


async def sync_host_hint(d: SvcDeps, lease: HostHintLease | None = None) -> HostHintLease | None:
    if not d.hub.user_agent_online:
        return None
    # The adapter is shared with H16 by the Windows backend's short sample cache.
    adapter = await asyncio.to_thread(d.netprobe._net.wsl_adapter)
    if adapter is not None:
        adapter_key = tuple(getattr(adapter, field, None) for field in ("name", "ipv4", "prefix_length"))
    else:
        adapter_key = None
    holder = getattr(d.hub, "holder", None)
    d.netprobe.state.host_ip = adapter.ipv4 if adapter else None
    if lease is None or lease.holder is not holder or lease.adapter != adapter_key:
        await d.netprobe.agent_endpoint()
    if d.netprobe._networking_mode == "mirrored":
        d.netprobe.state.host_ip = "127.0.0.1"
        d.netprobe.state.wsl_subnet = None
    if not d.netprobe.state.host_ip:
        return None
    payload = d.netprobe.host_json()
    facts = {key: value for key, value in payload.items() if key != "written_ms"}
    if lease is not None and lease.holder is holder and lease.adapter == adapter_key:
        if lease.facts == facts and time.monotonic() < lease.expires:
            return lease
    try:
        result = await d.hub.call("wsl.host.update", payload, timeout_s=5)
    except WaError as exc:
        if exc.code != "NOT_READY":
            raise
        log.info("User agent disconnected before host-hint update; retry next round",
                 extra={"op": "wsl.host.update", "code": "NOT_READY"})
        return None
    if isinstance(result, dict) and result.get("written") is True:
        # /run is cleared on guest restart, even when it returns to the same IP.
        return HostHintLease(holder, adapter_key, facts, time.monotonic() + 60)
    return None


TEMP_VOLUME_TIMEOUT_S = 5


async def sync_temp_volume(d: SvcDeps) -> None:
    """R6-118:会话代理采样它自己 ``%TEMP%`` 所在卷(chatlog 副本落盘处),服务据此产生/恢复 ``WINAGENT_TEMP_DISK_LOW``。

    会话代理不在线或本轮取不到 ⇒ 告警状态保持不变,下一轮再取。
    """
    if not d.hub.user_agent_online:
        return
    try:
        out = await d.hub.call("metrics.temp-volume", {}, timeout_s=TEMP_VOLUME_TIMEOUT_S)
    except WaError as exc:
        log.info("会话代理临时目录卷本轮未取到", extra={"op": "monitor.temp_volume", "code": exc.code})
        return
    if isinstance(out, dict):
        await asyncio.to_thread(d.monitor.check_temp_volume, volume=out.get("volume"),
                                free_bytes=out.get("free_bytes"))


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="qtrade-winagent-svc")
    ap.add_argument("--root", default=None, help="%%ProgramData%%\\QTrade\\winagent(--dev 下必填)")
    ap.add_argument("--config", default=None, help="winagent.toml 路径(默认 <root>\\winagent.toml)")
    ap.add_argument("--install-user-sid", default="",
                    help="安装用户 SID(R3-12 仲裁前的安全校验基准)")
    ap.add_argument("--dev", action="store_true", help="用假后端起一份本机实例(仅开发;不碰任何真系统状态)")
    ap.add_argument("--service", action="store_true", help="Run under Windows Service Control Manager")
    args = ap.parse_args(argv)
    if not args.dev and not validate_install_sid(args.install_user_sid):
        ap.error("--install-user-sid must identify the installing user")
    if args.service and args.dev:
        ap.error("--service cannot be combined with --dev")
    if args.dev and not args.root:
        # 不给 --root 时默认 root **就是生产目录**,--dev 的假后端会把 winagent.db/vault/内核/备份写进真机生产位置。
        # 这里选「拒绝启动」而不是「默认到临时目录」:临时目录是隐式的,假熵会悄悄堆在 %TEMP% 里且仍可能被当真;
        # 显式给 --root 零歧义、零写入,也正是 README §3 示例的写法。
        ap.error("--dev 必须显式给 --root(否则默认落进生产目录 %ProgramData%\\QTrade\\winagent);"
                 "照 README §3 的写法:--dev --root /tmp/wa-dev")
    if args.service:
        from .service_host import dispatch
        return dispatch(args, run_service)
    return run_service(args, threading.Event(), lambda: None)


def run_service(args: Any, stop_event: threading.Event, on_ready: Callable[[], None]) -> int:
    from .startup import record_startup_failure, startup_diagnostic
    phase = ["configuration"]
    try:
        return _run_service_impl(args, stop_event, on_ready, phase)
    except Exception as error:
        record_startup_failure(args.root or DEFAULT_ROOT, startup_diagnostic(error, phase[0]))
        return 2


def _run_service_impl(args: Any, stop_event: threading.Event, on_ready: Callable[[], None], phase: list[str]) -> int:
    root = args.root or DEFAULT_ROOT
    config_path = args.config or os.path.join(root, "winagent.toml")
    if not args.dev and not os.path.isfile(config_path):
        raise FileNotFoundError(config_path)
    cfg = load_cfg(read_toml(config_path))
    setup_logging(cfg.log.level, None if args.dev else os.path.join(root, "logs"))
    phase[0] = "dependencies"
    d = build_real_deps(cfg, root=root, install_user_sid=args.install_user_sid, fake=args.dev)
    d.config_path = None if args.dev else config_path                    # R6-88:#43 写回真值;--dev 不落盘
    listeners = Listeners(cfg.api.port)
    tasks: set[asyncio.Task] = set()                                   # 留住后台任务引用,防被 GC
    console_pipe = ConsoleTokenPipe(d.hub._backend, pipe_name=cfg.api.pipe_console,
                                    install_user_sid=args.install_user_sid, tokens=d.tokens,
                                    endpoint_provider=d.netprobe.agent_endpoint)

    async def boot() -> None:
        phase[0] = "vault"
        await load_tokens(d)
        alert = d.vault.startup_selfcheck()                            # 熵缺失 / ACL 放宽 ⇒ VAULT_ENTROPY_MISSING
        if alert:
            d.alerts.firing(alert["code"], subject=alert["subject"], severity=alert["severity"],
                            evidence=alert["evidence"])
        phase[0] = "ipc"
        await d.hub.start()
        await console_pipe.start()
        if not args.dev:
            await d.hub._backend.wait_ready(cfg.api.pipe_user)
            await d.hub._backend.wait_ready(cfg.api.pipe_console)
        await d.netprobe.refresh()
        # 真机:d.listen = **真正绑上的**集合(vEthernet 没绑上时与期望不一致 ⇒ 周期任务报 H16 并补绑)
        d.listen = d.netprobe.desired_listen() if args.dev else listeners.actual()
        d.netprobe.firewall_ensure()
        tasks.add(asyncio.create_task(periodic(d, None if args.dev else listeners), name="wa-periodic"))

    app = build_app(d)

    @app.on_event("startup")
    async def _startup() -> None:                                       # noqa: D401
        await boot()

    import uvicorn
    # 规格要求同时听 127.0.0.1 和 vEthernet (WSL)。uvicorn 单 host 只会绑 desired_listen()[0],
    # WSL 里的 Agent 打到网关地址会连不上。这里把期望集合里的每个地址都绑上;
    # vEthernet 此刻不存在就跳过(Listeners.open 记 warn),由周期任务补绑。
    phase[0] = "http_bind"
    listeners.open((LOOPBACK,) if args.dev else d.netprobe.desired_listen())
    log.info("WinAgent 服务启动", extra={"op": "svc.start", "code": "OK",
                                        "kv": {"listen": ",".join(listeners.actual()), "port": cfg.api.port}})
    server = uvicorn.Server(uvicorn.Config(app, ws="websockets", log_config=None,
                                          timeout_graceful_shutdown=10))
    listeners.server = server
    async def serve() -> None:
        serving = asyncio.create_task(server.serve(sockets=list(listeners.sockets.values())))
        ready = False
        try:
            while not serving.done():
                if stop_event.is_set():
                    server.should_exit = True
                else:
                    for task in (console_pipe._task, d.hub._accept_task):
                        if task is not None and task.done():
                            task.result()
                            raise RuntimeError("WinAgent pipe listener stopped")
                if server.started and not ready and not stop_event.is_set():
                    ready = True
                    phase[0] = "running"
                    on_ready()
                await asyncio.sleep(0.05)
            await serving
            if not ready and not stop_event.is_set():
                raise RuntimeError("WinAgent HTTP startup did not become ready")
        finally:
            server.should_exit = True
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await console_pipe.stop()
            await d.hub.stop()
            if not serving.done():
                await serving

    try:
        asyncio.run(serve())
    finally:
        for sock in listeners.sockets.values():
            sock.close()
        d.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
