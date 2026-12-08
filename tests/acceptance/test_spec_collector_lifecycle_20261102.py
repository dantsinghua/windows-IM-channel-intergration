"""R6-120 §4：B2 后端独立红例，先 A3、后 A1。

真实 AgentApp / InstitutionCollectorHost / XunjiaV22Host / bridge / Store。
只替换外部网关、宿主后端和 HTTP server；不实现替身生命周期。
每个线程 barrier 都在 finally 释放，asyncio.run 等线程池退出后才清理临时目录。
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
import hashlib
from pathlib import Path
import socket
import threading
import time

import pytest

from qtrade_agent.app import AgentApp
from qtrade_agent.config import AgentConfig
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from qtrade_agent.runtime import FakeAdb, FakeContainers
from qtrade_agent.runtime.runtime import FakeFs
from qtrade_agent.scheduler import Scheduler
from qtrade_agent.vault_client import FakeVault
from qtrade_agent.webhook import FakeHttp
from qtrade_agent.winagent_client import FakeWinAgent
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import CONTRACT, InstitutionKeys
from server.receiver_ledger import account_lock


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """拒绝任何真实 TCP 出口，且不读取操作员的外部配置或授权。"""
    monkeypatch.setenv("XUNJIA_INSTITUTION_CONFIG", str(tmp_path / "absent.json"))
    monkeypatch.delenv("QTRADE_WECHAT_CAPTURE_GRANTS", raising=False)
    attempts = []

    def no_network(*args, **kwargs):
        attempts.append("network call blocked")
        raise AssertionError("B2 acceptance must not access a real network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    yield
    assert not attempts, "A production path attempted real network I/O"


@pytest.fixture
def agent(tmp_path):
    wa = FakeWinAgent()
    cfg = AgentConfig()
    cfg = replace(cfg, device_profiles=replace(cfg.device_profiles,
        library=str(Path(__file__).resolve().parents[2] / "installer/rootfs/profiles/device_profiles.json")))
    app = AgentApp(
        cfg, db_path=":memory:", data_dir=str(tmp_path / "agent"),
        containers=FakeContainers(), adb=FakeAdb(), fs=FakeFs(),
        vault=FakeVault(), winagent_transport=wa,
        winagent_base_url="http://winagent.invalid:17610", winagent_token=wa.token,
        http=FakeHttp(), wsl_total_mb=11264, boot_poll_s=0,
    ).open()
    yield app
    app.store.close()


class DownloadBarrier:
    """仅外部 HTTP download 的同步屏障，不替代 host/bridge/run_once。"""

    def __init__(self, loop):
        self.loop = loop
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def download(self):
        self.loop.call_soon_threadsafe(self.entered.set)
        try:
            if not self.release.wait(10):
                raise AssertionError("test did not release the download barrier")
            return None
        finally:
            self.finished.set()


class MemoryGateway:
    def __init__(self, path, *, download=None, upload_error=None):
        self.queue_identity = ("https://gateway.invalid", path)
        self._download = download
        self._upload_error = upload_error

    def download(self):
        return self._download() if self._download else None

    def upload(self, name, content):
        if self._upload_error:
            raise self._upload_error
        return {"file_key": name}


def institution(agent, tmp_path, *, barrier=None, upload_error=None):
    auth = GatewayAuth("synthetic-b2-key", b"0123456789abcdef")
    host = InstitutionCollectorHost(
        store=agent.store, bus=agent.bus, loop=asyncio.get_running_loop(),
        keys=InstitutionKeys.from_auth(auth),
        config={"base_url": "https://gateway.invalid", "workbench_name": "B2 test", "auth": auth, "contract": CONTRACT},
        settings=agent.collector_reporting_settings, data_dir=tmp_path,
        legacy_inbox_disabled=lambda: True, friends_provider=lambda row: [],
        organization_provider=lambda row: {"org_state": "empty", "org": {"departments": [], "members": []}},
        client_factory=lambda path: MemoryGateway(
            path, download=barrier.download if barrier and path.startswith("xd") else None,
            upload_error=upload_error,
        ),
    )
    agent.xunjia_v22_host = host
    return host


def account_host(parent, agent, aid="qd91", uid="900001"):
    acquire_lease(parent)
    agent.store.ensure_account(aid, "qidian", state="running", self_uid=uid)
    child = parent._make_host(agent.store.get_account_full(aid))
    parent.hosts[(aid, uid)] = child
    return child


def acquire_lease(parent):
    """以真实 OS 租约布置已获得执行权的 owner，不启动无关调度。"""
    if parent._lease is not None:
        return
    lease = account_lock(parent.root / "collector-worker", parent.keys.binding(parent.workbench, "directory"), blocking=False)
    lease.__enter__()
    parent._lease = lease
    parent.active = True
    parent._starting = asyncio.get_running_loop().create_future()
    parent._starting.set_result(None)


def lease_available(parent):
    try:
        with account_lock(parent.root / "collector-worker", parent.keys.binding(parent.workbench, "directory"), blocking=False):
            return True
    except BlockingIOError:
        return False


async def captured_stop(owner):
    """兼容旧异常与新 StopReport，断言最终依赖/行为，不靠缺新属性造红。"""
    try:
        return await owner.stop()
    except Exception as exc:
        return exc


async def release_and_drain(barrier, tasks=()):
    barrier.release.set()
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
    # 随后的真实 parent.stop 仍要使用 to_thread 发布最终目录。
    # 完整 executor 排空由最外层 asyncio.run 在场景 finally 之后执行。
    assert await asyncio.to_thread(barrier.finished.wait, 5), "synthetic I/O thread did not exit"


def test_a3_first_failed_owner_does_not_leave_later_real_host_accepting(agent, tmp_path):
    """拦截错误修法：顺序 await 首 host 抛异常就跳过其他 owner。"""
    async def scenario():
        parent = institution(agent, tmp_path)
        first = account_host(parent, agent)
        later = account_host(parent, agent, "qd92", "900002")
        # 注入已失败的执行句柄；stop 本身完全使用产品实现。
        failed_worker = asyncio.get_running_loop().create_future()
        failed_worker.set_exception(OSError("synthetic worker failure"))
        first._worker = failed_worker
        await later.start()
        try:
            await captured_stop(parent)
            assert not later._active, "first owner failure left the later real Xunjia host accepting work"
        finally:
            # 只回收本例故障句柄；不让它阻止测试资源退出。
            first._worker = None
            await later.stop()
            await parent.stop()
    asyncio.run(scenario())


def test_a3_cancelled_tick_keeps_serial_ownership_until_real_thread_exits(agent, tmp_path):
    """拦截错误修法：取消 to_thread awaiter 即释放 tick 锁。"""
    async def scenario():
        barrier = DownloadBarrier(asyncio.get_running_loop())
        parent = institution(agent, tmp_path, barrier=barrier)
        child = account_host(parent, agent)
        tick = asyncio.create_task(child.run_once())
        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            tick.cancel()
            # 等取消送达；允许修复后 run_once 继续等待真实线程完成。
            with suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(asyncio.shield(tick), .1)
            assert child._tick_lock.locked(), "cancelled awaiter released tick ownership while download thread was live"
        finally:
            await release_and_drain(barrier, (tick,))
            await parent.stop()
    asyncio.run(scenario())


def test_a3_scheduler_stop_keeps_store_open_while_real_collector_thread_is_live(agent, tmp_path):
    """拦截错误修法：scheduler 取消 runner 后 app 直接关闭 Store。"""
    async def scenario():
        barrier = DownloadBarrier(asyncio.get_running_loop())
        parent = institution(agent, tmp_path, barrier=barrier)
        child = account_host(parent, agent)
        # 仅启动这一条真实 scheduler -> host.run_once -> bridge -> I/O 链。
        agent.scheduler = Scheduler()
        agent.scheduler.register("b2-collector-tick", 3600, child.run_once, run_immediately=True)
        await agent.scheduler.start()
        agent._started = True
        stopping = None
        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            stopping = asyncio.create_task(captured_stop(agent))
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(stopping), .2)
            usable = True
            try:
                agent.store.settings_get("b2-probe")
            except (RuntimeError, AssertionError):
                usable = False
            assert usable, "AgentApp closed Store while its scheduled real collector thread was still live"
        finally:
            await release_and_drain(barrier, (stopping,) if stopping else ())
            await agent.scheduler.stop()
    asyncio.run(scenario())


def test_a3_failed_final_directory_publication_retains_real_execution_lease(agent, tmp_path):
    """拦截错误修法：吞最终发布异常后仍释放租约并报 stopped。"""
    async def scenario():
        parent = institution(agent, tmp_path, upload_error=OSError("synthetic gateway unavailable"))
        acquire_lease(parent)
        try:
            await captured_stop(parent)
            assert not lease_available(parent), "failed final directory publication released the live owner's OS lease"
        finally:
            if parent._lease is not None:
                parent._lease.__exit__(None, None, None)
                parent._lease = None
    asyncio.run(scenario())


def test_a3_production_shutdown_hook_keeps_loop_when_real_agent_stop_fails(agent, tmp_path, monkeypatch):
    """拦截错误修法：生产 main finally 无条件 should_exit=True。"""
    from qtrade_agent import main as entry
    import uvicorn

    servers = []

    class NoSocketServer:
        def __init__(self, config):
            self.should_exit = False
            servers.append(self)

        def run(self):
            async def scenario():
                parent = institution(agent, tmp_path)
                child = account_host(parent, agent)
                failed_worker = asyncio.get_running_loop().create_future()
                failed_worker.set_exception(OSError("synthetic worker failure"))
                child._worker = failed_worker
                try:
                    with suppress(Exception):
                        await agent.shutdown_hook()
                    assert not self.should_exit, "production hook requested loop exit despite failed real AgentApp.stop"
                finally:
                    child._worker = None
                    await parent.stop()
            asyncio.run(scenario())

    monkeypatch.setattr(entry, "build", lambda *args, **kwargs: (agent, object()))
    monkeypatch.setattr(entry, "_attach_screen", lambda *args: None)
    monkeypatch.setattr(entry, "install_log_masking", lambda: None)
    monkeypatch.setattr(uvicorn, "Server", NoSocketServer)
    entry.main(["--config", str(tmp_path / "absent.toml"), "--db", ":memory:"])
    assert len(servers) == 1


def store_usable(store):
    try:
        store.settings_get("b2-live-dependency-probe")
        return True
    except (RuntimeError, AssertionError):
        return False


async def observe_pending(task, seconds=.2):
    """只观察，不取消被测 owner；实际进度由 I/O barrier 决定。"""
    with suppress(TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), seconds)


def native_command(binding, account_epoch):
    return {
        "owner_user_id": binding.owner_user_id, "account_uid": binding.account_uid,
        "workbench_id": binding.workbench_id, "channel": binding.channel,
        "kind": "send_text", "op": "send_text", "account_epoch": account_epoch,
        "command_id": "b2-native-command", "peer_id": "900003", "text": "synthetic inquiry",
        "content_hash": hashlib.sha256(b"synthetic inquiry").hexdigest(),
        "control_version": 1, "expires_at": time.time() + 60, "transport": "oss",
        "business_version": "2.2", "source_watermark": 0,
    }


def test_a3_extra_timed_out_native_port_retains_lease_until_bus_call_finishes(agent, tmp_path, monkeypatch):
    """NativePort 回 UNKNOWN 后真实 Bus 仍在外部发送边界，不能释放 host 租约。"""
    async def scenario():
        parent = institution(agent, tmp_path)
        child = account_host(parent, agent)
        parent.active = True
        acquire_lease(parent)
        entered, release = asyncio.Event(), asyncio.Event()

        from dataclasses import replace as replace_cfg
        from types import SimpleNamespace
        from time import time as wall_clock
        from qtrade_agent.adapters.qidian.adapter import QidianAdapter
        from qtrade_agent.adapters.qidian.ui import QidianUi
        from relay_private.device import Device

        cfg = agent.bus.cfg
        bounded_cfg = replace_cfg(cfg, bus=replace_cfg(cfg.bus, confirm_timeout_qidian_ms=20))
        monkeypatch.setattr(agent.bus, "cfg", bounded_cfg)
        device = Device(SimpleNamespace(store=agent.store, clock=wall_clock))

        async def block_after_native_submission(acct, *, window, native_id, text, send_xy, authorize):
            if (authorize() is not True or window != device.window or native_id != device.peer
                    or device.page != "chat" or device.editor != text):
                return {"committed": False, "reason": "isolated-device-compare-failed"}
            device.taps.append((native_id, text))
            entered.set()
            await release.wait()
            return {"committed": True}

        ui = QidianUi(adb=device, private_commit=block_after_native_submission, sleep=device.sleep)
        poller = SimpleNamespace(cfg=bounded_cfg, clock=agent.bus.clock, poll_maindb=lambda *_: None)
        adapter = QidianAdapter(poller, sender=ui.send, store=agent.store)
        monkeypatch.setitem(agent.bus.adapters, "qidian", adapter)
        # 真实 port 自有 1 秒预算，只缩到其合法最小值，不改超时实现。
        # The private port uses the signed lifetime as the external waiting budget.
        # A busy event loop admits the real Bus future after its surrounding
        # caller has started waiting. Both deadlines then expire independently.
        # No result, send guard or timeout implementation is substituted.
        from threading import Event as ThreadEvent
        original_factory = child.port.command_factory
        admission_delay = ThreadEvent()
        def after_queue_delay(account_id, signed):
            native = original_factory(account_id, signed)
            child.port.loop.call_soon_threadsafe(admission_delay.wait, 0.35)
            return native
        child.port.command_factory = after_queue_delay
        await child.start()
        command = native_command(child.binding, agent.store.native_identity("qd91").get("epoch", 0))
        device.peer = command["peer_id"]
        command["expires_at"] = child.port.clock() + 4.25
        execution = asyncio.create_task(asyncio.to_thread(child.ledger.execute, command, child._send))
        stopping = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            outcome = await asyncio.wait_for(asyncio.shield(execution), 5)
            assert outcome["status"] == "unknown", "fixture did not reach a real native timeout"
            assert not child.port.quiescent(), "fixture has no outstanding native coroutine"
            stopping = asyncio.create_task(captured_stop(parent))
            await observe_pending(stopping)
            assert not lease_available(parent), "host released its OS lease while timed-out NativePort still owned a live Bus call"
        finally:
            release.set()
            # 在 Store 仍打开时收取原生结果；不把 UNKNOWN 当静默。
            await agent.bus.close()
            await asyncio.wait_for(execution, 5)
            if stopping:
                await asyncio.wait_for(stopping, 5)
            await parent.stop()
        assert device.taps == [(command["peer_id"], command["text"])]
    asyncio.run(scenario())


def test_a3_extra_bus_native_thread_keeps_store_open_until_real_io_finishes(agent, tmp_path, monkeypatch):
    """Bus.cancel/finalize UNKNOWN 不等于其适配器底层线程退出。"""
    from qtrade_agent.models import Command

    async def scenario():
        barrier = DownloadBarrier(asyncio.get_running_loop())
        parent = institution(agent, tmp_path)
        account_host(parent, agent)

        async def native_sender(acct, peer, text):
            await asyncio.to_thread(barrier.download)
            return False

        monkeypatch.setattr(agent.adapters["qidian"], "_sender", native_sender)
        submission = asyncio.create_task(agent.bus.submit(Command(
            "qd91", "send_text", {"session": "900003", "text": "synthetic inquiry"},
            idempotency_key="b2-bus-thread",
        )))
        stopping = None
        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            assert not agent.bus.account_quiescent("qd91"), "fixture did not enter the real Bus"
            stopping = asyncio.create_task(captured_stop(agent))
            await observe_pending(stopping)
            assert store_usable(agent.store), "AgentApp closed Store while a real Bus native I/O thread was still live"
        finally:
            barrier.release.set()
            if stopping:
                await asyncio.wait_for(stopping, 5)
            await asyncio.wait_for(submission, 5)
            await asyncio.get_running_loop().shutdown_default_executor()
            assert barrier.finished.is_set()
    asyncio.run(scenario())


class PublicationBarrier:
    """最终目录 HTTP 上传边界；记录实际重叠 I/O，而非 stop 调用次数。"""

    def __init__(self, loop):
        self.loop = loop
        self.entered, self.overlap = asyncio.Event(), asyncio.Event()
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.active = 0
        self.maximum = 0
        self.calls = 0

    def upload(self, name, content):
        with self.lock:
            self.active += 1
            self.calls += 1
            self.maximum = max(self.maximum, self.active)
            if self.active > 1:
                self.loop.call_soon_threadsafe(self.overlap.set)
        self.loop.call_soon_threadsafe(self.entered.set)
        try:
            if not self.release.wait(10):
                raise AssertionError("test did not release publication I/O")
            return {"file_key": name}
        finally:
            with self.lock:
                self.active -= 1


@pytest.mark.parametrize("waiter_end", ["cancel", "timeout"])
def test_a3_extra_stop_waiter_retry_reuses_final_publication(agent, tmp_path, monkeypatch, waiter_end):
    """调用方退出等待后重试 stop，不能启动第二个最终目录 I/O。"""
    async def scenario():
        parent = institution(agent, tmp_path)
        acquire_lease(parent)
        barrier = PublicationBarrier(asyncio.get_running_loop())
        gateway = MemoryGateway("xj_dir_v1")
        monkeypatch.setattr(gateway, "upload", barrier.upload)
        monkeypatch.setattr(parent.publisher, "client", lambda path: gateway)
        stopping = asyncio.create_task(parent.stop())
        retry = None
        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            if waiter_end == "cancel":
                stopping.cancel()
                with suppress(asyncio.CancelledError):
                    await stopping
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(stopping, .02)
            assert not lease_available(parent), "caller cancellation already lost the owner lease"
            retry = asyncio.create_task(parent.stop())
            with suppress(TimeoutError):
                await asyncio.wait_for(barrier.overlap.wait(), .2)
            # SnapshotPublisher 本身有锁，重入可能在锁外排队而非同时 upload。
            barrier.release.set()
            await asyncio.wait_for(retry, 5)
            await asyncio.get_running_loop().shutdown_default_executor()
            assert barrier.calls == 1, "retry started another final directory upload instead of joining the original managed stop"
            assert barrier.maximum == 1
        finally:
            barrier.release.set()
            await asyncio.gather(stopping, *([retry] if retry else []), return_exceptions=True)
            await asyncio.get_running_loop().shutdown_default_executor()
            assert barrier.active == 0
            if parent._lease is not None:
                parent._lease.__exit__(None, None, None)
                parent._lease = None
    asyncio.run(scenario())


class ConfiguredMemoryGateway(MemoryGateway):
    """只替换外部连接，保留实际 host 传入的 URL / 认证快照供行为核验。"""

    def __init__(self, config, auth, path):
        super().__init__(path)
        self.queue_identity = (config["base_url"], path)
        self.synthetic_credential = auth.key


def isolate_configured_gateway(agent, monkeypatch):
    from relay import file_gateway_connection
    from qtrade_agent.adapters.qidian.maindb import LocalSqliteMainDb

    def connect(config, auth, *, path="xj_dir_v1", **kwargs):
        return ConfiguredMemoryGateway(config, auth, path)

    monkeypatch.setattr(file_gateway_connection, "connection_client", connect)
    monkeypatch.setattr(agent, "_maindb_factory", lambda uid, acct: LocalSqliteMainDb(
        str(Path(agent.data_dir) / "absent-synthetic-native.db")))

    async def native_presence(row):
        return {"state": "online", "self_uid": row["self_uid"], "code": "NATIVE_PRESENCE_CONFIRMED"}

    monkeypatch.setattr(agent, "_xunjia_institution_presence", native_presence)


def fail_first_started_snapshot_read(agent, monkeypatch):
    """在真实 start 已启动子 host/任务后注入一次持久配置读取 I/O 故障。"""
    from qtrade_agent.ossbox.collector_settings import SETTINGS_KEY
    read = agent.store.settings_get
    observations = []

    def read_with_one_fault(key):
        host = agent.xunjia_v22_host
        if (key == SETTINGS_KEY and not observations and host is not None
                and host.active and host._tasks):
            assert host._lease is not None and not lease_available(host)
            observations.append((host, tuple(host.hosts.values()), tuple(host._tasks)))
            raise OSError("synthetic settings read failed after workers started")
        return read(key)

    monkeypatch.setattr(agent.store, "settings_get", read_with_one_fault)
    return observations


async def save_config(agent, *, replacement=False):
    await agent.collector_reporting_settings.save({
        "workbench_name": "B2 replacement" if replacement else "B2 initial",
        "base_url": "https://new-gateway.invalid" if replacement else "https://old-gateway.invalid",
        "key": "synthetic-new-key" if replacement else "synthetic-old-key",
        "sm4_key": "fedcba9876543210" if replacement else "0123456789abcdef",
    }, actor="b2-independent-test")
    return agent.collector_reporting_settings.saved()


@pytest.mark.parametrize("replace_saved", [False, True], ids=["same-revision", "new-revision"])
def test_a1_failed_partial_start_reconstructs_host_before_retry(agent, tmp_path, monkeypatch, replace_saved):
    """部分启动失败后的对象不可复用；新 revision 和同 revision 都须旧先静默。"""
    async def scenario():
        isolate_configured_gateway(agent, monkeypatch)
        await save_config(agent)
        agent.store.ensure_account("qd91", "qidian", state="running", self_uid="900001")
        observations = fail_first_started_snapshot_read(agent, monkeypatch)
        try:
            await agent._configure_xunjia_v22()
            assert observations, "fixture did not reach a partial real start"
            old, children, tasks = observations[0]
            assert not old.active and all(not child._active for child in children)
            assert all(task.done() for task in tasks), "failed old host has not drained"
            if replace_saved:
                await save_config(agent, replacement=True)
            await agent._configure_xunjia_v22()
            assert agent.xunjia_v22_host is not old, "retry reused the failed host object instead of constructing from a fresh immutable snapshot"
            assert not old.active, "retry revived the failed old owner"
        finally:
            await agent.stop()
    asyncio.run(scenario())


def test_a1_latest_applied_revision_uses_latest_transport_and_credentials(agent, tmp_path, monkeypatch):
    """保存新 URL/secretref/revision 后不能用旧 transport 冒充 applied。"""
    async def scenario():
        isolate_configured_gateway(agent, monkeypatch)
        initial = await save_config(agent)
        stable_id = initial["workbench_id"]
        agent.store.ensure_account("qd91", "qidian", state="running", self_uid="900001")
        observations = fail_first_started_snapshot_read(agent, monkeypatch)
        try:
            await agent._configure_xunjia_v22()
            assert observations, "fixture did not reach a partial real start"
            latest = await save_config(agent, replacement=True)
            assert latest["credentials_ref"] != initial["credentials_ref"]
            assert latest["revision"] != initial["revision"]
            assert latest["workbench_id"] == stable_id
            await agent._configure_xunjia_v22()
            host = agent.xunjia_v22_host
            assert host.applied_revision == latest["revision"]
            await host.probe_presence_once()
            await host.reconcile_accounts()
            child = host.hosts[("qd91", "900001")]
            transport = child.bridge.adapters["oss"]
            actual = (transport.inbound.queue_identity[0], transport.inbound.synthetic_credential,
                      transport.outbound.queue_identity[0], transport.outbound.synthetic_credential)
            assert actual == ("https://new-gateway.invalid", "synthetic-new-key",
                              "https://new-gateway.invalid", "synthetic-new-key"), "latest revision was marked applied while the real transport still used old URL/credentials"
        finally:
            await agent.stop()
    asyncio.run(scenario())


def fault_old_gateway_uploads(monkeypatch):
    """旧网关可恢复的 I/O 故障；不替换 stop 或配置应用逻辑。"""
    original = ConfiguredMemoryGateway.upload
    recovered = threading.Event()
    old_attempts = []

    def upload(gateway, name, content):
        if gateway.queue_identity[0] == "https://old-gateway.invalid":
            old_attempts.append(name)
            if not recovered.is_set():
                raise OSError("synthetic old gateway is unreachable")
        return original(gateway, name, content)

    monkeypatch.setattr(ConfiguredMemoryGateway, "upload", upload)
    return recovered, old_attempts


def test_a1_prelease_failure_rebuilds_without_offline_to_dead_old_url(agent, tmp_path, monkeypatch):
    """未拥有租约/worker 的失败对象无需向失效旧 URL 发布 offline。"""
    from server import receiver_ledger

    async def scenario():
        isolate_configured_gateway(agent, monkeypatch)
        await save_config(agent)
        recovered, old_uploads = fault_old_gateway_uploads(monkeypatch)
        real_lock = receiver_ledger.account_lock
        failed_hosts = []

        def fail_before_enter(path, binding, *, blocking=True):
            if Path(path).name == "collector-worker" and not failed_hosts:
                old = agent.xunjia_v22_host
                assert old is not None and old._lease is None
                assert not old.active and not old.hosts and not old._tasks
                failed_hosts.append(old)
                # 在返回上下文管理器之前失败，即尚未调用 lease.__enter__。
                raise OSError("synthetic lease construction failed before enter")
            return real_lock(path, binding, blocking=blocking)

        monkeypatch.setattr(receiver_ledger, "account_lock", fail_before_enter)
        try:
            await agent._configure_xunjia_v22()
            assert len(failed_hosts) == 1
            old = failed_hosts[0]
            latest = await save_config(agent, replacement=True)
            await agent._configure_xunjia_v22()
            current = agent.xunjia_v22_host
            assert current is not old and current.active, "pre-lease failed object was reused or blocked rebuilding the new configuration"
            assert current.config["base_url"] == "https://new-gateway.invalid"
            assert current.applied_revision == latest["revision"]
            assert old_uploads == [], "unowned failed object attempted offline publication to the dead old URL"
        finally:
            # 仅测试清理时恢复故障 I/O，不吞掉真实 stop 异常。
            recovered.set()
            await agent.stop()
    asyncio.run(scenario())


def test_a1_owned_partial_failure_retries_drain_before_rebuilding(agent, tmp_path, monkeypatch):
    """已持租约失败必须保 owner；网关恢复后重试需先收完旧对象再构造新配置。"""
    async def scenario():
        isolate_configured_gateway(agent, monkeypatch)
        await save_config(agent)
        observations = fail_first_started_snapshot_read(agent, monkeypatch)
        recovered, old_uploads = fault_old_gateway_uploads(monkeypatch)
        try:
            await agent._configure_xunjia_v22()
            assert observations, "fixture did not reach a lease-owning partial start"
            old = observations[0][0]
            assert old_uploads, "fixture did not fail the final offline publication"
            assert old._lease is not None and not lease_available(old), "owned failed host lost its lease before close succeeded"
            latest = await save_config(agent, replacement=True)
            await agent._configure_xunjia_v22()
            assert agent.xunjia_v22_host is old and not lease_available(old), "new configuration replaced an undrained owner"
            assert agent.collector_reporting_settings.applied_revision != latest["revision"]
            # 恢复外部网关后，重试必须续收尾，而不是再抢自己持有的租约。
            recovered.set()
            await agent._configure_xunjia_v22()
            current = agent.xunjia_v22_host
            assert current is not old and current.active, "retry never drained the owned failed host before rebuilding"
            assert lease_available(old), "old lease remained held after replacement"
            assert current.config["base_url"] == "https://new-gateway.invalid"
            assert current.applied_revision == latest["revision"]
        finally:
            recovered.set()
            await agent.stop()
    asyncio.run(scenario())


def test_a3_admission_stop_pending_rejects_new_scheduler_work(agent, tmp_path, monkeypatch):
    """停止等待者取消后，start 不能重新接纳真实 scheduler→disk_tick 工作。"""
    async def scenario():
        loop = asyncio.get_running_loop()
        parent = institution(agent, tmp_path)
        acquire_lease(parent)
        barrier = PublicationBarrier(loop)
        gateway = MemoryGateway("xj_dir_v1")
        monkeypatch.setattr(gateway, "upload", barrier.upload)
        monkeypatch.setattr(parent.publisher, "client", lambda path: gateway)
        admitted = asyncio.Event()

        class ObservedDisk:
            def free_mb(self, path):
                loop.call_soon_threadsafe(admitted.set)
                return 102400

        monkeypatch.setattr(agent.maintenance, "disk", ObservedDisk())
        agent.scheduler = Scheduler()
        agent.scheduler.register("b2-real-disk-tick", 3600, agent.disk_tick, run_immediately=True)
        stopping = asyncio.create_task(agent.stop())
        restart = None
        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            stopping.cancel()
            with suppress(asyncio.CancelledError):
                await stopping
            assert not lease_available(parent) and store_usable(agent.store)
            restart = asyncio.create_task(agent.start(recover=False))
            with suppress(RuntimeError):
                await observe_pending(restart)
            with suppress(TimeoutError):
                await asyncio.wait_for(admitted.wait(), .2)
            assert not admitted.is_set(), "start admitted a new real scheduler worker while previous stop still owned pending I/O"
        finally:
            if restart and not restart.done():
                restart.cancel()
            if restart:
                await asyncio.gather(restart, return_exceptions=True)
            barrier.release.set()
            await asyncio.gather(stopping, return_exceptions=True)
            await agent.scheduler.stop()
            if store_usable(agent.store):
                await agent.stop()
    asyncio.run(scenario())


def report_field(report, name):
    return report.get(name) if isinstance(report, dict) else getattr(report, name, None)


def test_a3_budget_internal_timeout_keeps_dependencies_then_resumes_same_stop(agent, tmp_path, monkeypatch):
    """R6-120 有限等待预算：返回 pending，原受管收尾继续，最终只能上传一次。"""
    import inspect

    # 缺能力是本用例断言失败，不做新类型顶层 import，不破坏其余用例收集。
    assert "wait_s" in inspect.signature(agent.stop).parameters, "R6-120 missing bounded stop(wait_s=...) capability"

    async def scenario():
        parent = institution(agent, tmp_path)
        acquire_lease(parent)
        barrier = PublicationBarrier(asyncio.get_running_loop())
        gateway = MemoryGateway("xj_dir_v1")
        monkeypatch.setattr(gateway, "upload", barrier.upload)
        monkeypatch.setattr(parent.publisher, "client", lambda path: gateway)
        stopping = asyncio.create_task(agent.stop(wait_s=.02))
        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            report = await asyncio.wait_for(stopping, 1)
            assert report_field(report, "phase") != "STOPPED"
            assert report_field(report, "quiescent") is False
            assert report_field(report, "pending"), "bounded stop lost the pending I/O identity"
            assert store_usable(agent.store) and not lease_available(parent)
            second = await asyncio.wait_for(agent.stop(wait_s=.02), 1)
            assert report_field(second, "pending")
            barrier.release.set()
            final = await asyncio.wait_for(agent.stop(wait_s=2), 3)
            assert report_field(final, "phase") == "STOPPED"
            assert not store_usable(agent.store)
            assert barrier.calls == 1, "budget retry created a second final-publication worker"
        finally:
            barrier.release.set()
            await asyncio.gather(stopping, return_exceptions=True)
            if store_usable(agent.store):
                await agent.stop(wait_s=2)
    asyncio.run(scenario())


def test_a3_final_admission_start_requested_during_stop_stays_rejected_after_stopped(agent, tmp_path, monkeypatch):
    """停止期间的 start 请求不能排到 STOPPED 后再获准启动；不提前取消等待者。"""
    async def scenario():
        loop = asyncio.get_running_loop()
        parent = institution(agent, tmp_path)
        acquire_lease(parent)
        barrier = PublicationBarrier(loop)
        gateway = MemoryGateway("xj_dir_v1")
        monkeypatch.setattr(gateway, "upload", barrier.upload)
        monkeypatch.setattr(parent.publisher, "client", lambda path: gateway)
        admitted, requested = asyncio.Event(), asyncio.Event()

        class ObservedDisk:
            def free_mb(self, path):
                loop.call_soon_threadsafe(admitted.set)
                return 102400

        monkeypatch.setattr(agent.maintenance, "disk", ObservedDisk())
        agent.scheduler = Scheduler()
        agent.scheduler.register("b2-after-stop-disk", 3600, agent.disk_tick, run_immediately=True)
        stopping = asyncio.create_task(agent.stop())
        restart = None

        async def request_start():
            requested.set()
            return await agent.start(recover=False)

        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            restart = asyncio.create_task(request_start())
            await asyncio.wait_for(requested.wait(), 5)
            assert not barrier.release.is_set() and not lease_available(parent)
            # 关键：保留 start 等待者，让 STOPPED 自然完成并释放生命周期锁。
            barrier.release.set()
            report = await asyncio.wait_for(stopping, 5)
            assert report_field(report, "phase") == "STOPPED"
            await asyncio.wait_for(asyncio.gather(restart, return_exceptions=True), 5)
            with suppress(TimeoutError):
                await asyncio.wait_for(admitted.wait(), .2)
            assert not admitted.is_set(), "start requested during STOP_REQUESTED was admitted after STOPPED and launched new scheduler work"
            assert not agent._started, "the stale queued start resurrected the stopped app"
        finally:
            barrier.release.set()
            await asyncio.gather(stopping, *([restart] if restart else []), return_exceptions=True)
            await agent.scheduler.stop()
    asyncio.run(scenario())


def test_a3_final_admission_late_factory_cannot_launch_recovery_after_stop_intent(agent, tmp_path, monkeypatch):
    """允许纯结构装配收尾，但停止意图后不得由迟到 factory 启动恢复外部 I/O。"""
    async def scenario():
        isolate_configured_gateway(agent, monkeypatch)
        saved = await save_config(agent)
        factory_read, release_factory = asyncio.Event(), asyncio.Event()
        recovery_io = asyncio.Event()
        vault_read = agent.vault.read

        async def blocked_read(name, **kwargs):
            if name == saved["credentials_ref"]:
                factory_read.set()
                await release_factory.wait()
            return await vault_read(name, **kwargs)

        async def observe_recovery_ping():
            recovery_io.set()
            return False

        monkeypatch.setattr(agent.vault, "read", blocked_read)
        # 真 _schedule_recovery→Runtime.dockerd_ok，仅替换容器后端外部探针。
        monkeypatch.setattr(agent.runtime._containers, "ping", observe_recovery_ping)
        agent.scheduler = Scheduler()
        starting = asyncio.create_task(agent.start(recover=True))
        try:
            await asyncio.wait_for(factory_read.wait(), 5)
            pending = await agent.stop(wait_s=.02)
            assert report_field(pending, "phase") != "STOPPED" and report_field(pending, "pending")
            assert store_usable(agent.store)
            release_factory.set()
            await asyncio.wait_for(asyncio.gather(starting, return_exceptions=True), 5)
            final = await agent.stop(wait_s=5)
            assert report_field(final, "phase") == "STOPPED"
            assert not recovery_io.is_set(), "late factory started real recovery I/O after stop intent, then relied on stop to chase it"
        finally:
            release_factory.set()
            await asyncio.gather(starting, return_exceptions=True)
            if store_usable(agent.store):
                await agent.stop(wait_s=5)
            await agent.scheduler.stop()
    asyncio.run(scenario())


def test_a3_final_admission_queued_bus_job_is_settled_without_execution(agent, tmp_path, monkeypatch):
    """停止被真实 host 线程挡住时，释放第一项也不得执行此前排队的第二项。"""
    from qtrade_agent.models import Command

    async def scenario():
        barrier = DownloadBarrier(asyncio.get_running_loop())
        parent = institution(agent, tmp_path, barrier=barrier)
        child = account_host(parent, agent)
        parent.active = True
        acquire_lease(parent)
        first_entered, release_first = asyncio.Event(), asyncio.Event()
        second_executed, second_requested = asyncio.Event(), asyncio.Event()

        async def native_sender(acct, peer, text):
            if text == "first synthetic command":
                first_entered.set()
                await release_first.wait()
            elif text == "second synthetic command":
                second_executed.set()
            return False

        monkeypatch.setattr(agent.adapters["qidian"], "_sender", native_sender)
        await child.start()
        first = asyncio.create_task(agent.bus.submit(Command("qd91", "send_text",
            {"session": "900003", "text": "first synthetic command"},
            idempotency_key="b2-stop-first", trace_id="b2-stop-first")))
        second = None

        async def submit_second():
            second_requested.set()
            return await agent.bus.submit(Command("qd91", "send_text",
                {"session": "900003", "text": "second synthetic command"},
                idempotency_key="b2-stop-queued", trace_id="b2-stop-queued"))

        try:
            await asyncio.wait_for(barrier.entered.wait(), 5)
            await asyncio.wait_for(first_entered.wait(), 5)
            second = asyncio.create_task(submit_second())
            await asyncio.wait_for(second_requested.wait(), 5)
            assert agent.bus._queues["qd91"].qsize() == 1, "fixture did not queue the second real Bus job"
            pending = await agent.stop(wait_s=.02)
            assert report_field(pending, "phase") != "STOPPED" and report_field(pending, "pending")
            release_first.set()
            await asyncio.wait_for(first, 5)
            assert store_usable(agent.store), "Store closed while the separate real collector thread was still live"
            assert not second_executed.is_set(), "Bus consumer executed the queued second command after stop intent while App drain was blocked elsewhere"
            row = agent.store.get_command("b2-stop-queued")
            assert row["started_ms"] is None, "queued command was marked started after stop intent"
            barrier.release.set()
            final = await agent.stop(wait_s=5)
            assert report_field(final, "phase") == "STOPPED"
            result = await asyncio.wait_for(second, 5)
            assert result.ok is False and result.error is not None and result.code != "TIMEOUT", "unexecuted queued command was not explicitly settled"
        finally:
            release_first.set()
            barrier.release.set()
            await asyncio.wait_for(asyncio.gather(first, *([second] if second else []), return_exceptions=True), 5)
            if store_usable(agent.store):
                await agent.stop(wait_s=5)
    asyncio.run(scenario())


def test_a3_api_shutdown_pending_blocks_nonbus_account_runtime_start(agent, tmp_path, monkeypatch):
    """真实 #83→drain middleware→账号 start：停止 pending 时不得绕过 Bus 启动 runtime。"""
    import httpx

    async def scenario():
        loop = asyncio.get_running_loop()
        parent = institution(agent, tmp_path)
        acquire_lease(parent)
        publication = PublicationBarrier(loop)
        gateway = MemoryGateway("xj_dir_v1")
        monkeypatch.setattr(gateway, "upload", publication.upload)
        monkeypatch.setattr(parent.publisher, "client", lambda path: gateway)
        agent.store.ensure_account("qd92", "qidian", state="stopped", self_uid="900002")
        agent.store.upsert_api_client(app_id="b2-shutdown-api", name="B2 synthetic administrator",
            level="admin", token="b2-synthetic-admin-token", allow_accounts=["qd92"],
            ip_allow=["127.0.0.1/32"])
        runtime_started, release_runtime = asyncio.Event(), asyncio.Event()
        containers = agent.runtime._containers
        fake_start = containers.start

        async def observe_container_start(name):
            await fake_start(name)
            runtime_started.set()
            await release_runtime.wait()

        monkeypatch.setattr(containers, "start", observe_container_start)
        api = agent.create_api()
        transport = httpx.ASGITransport(app=api, client=("127.0.0.1", 43210))
        baseline_tasks = set(asyncio.all_tasks())
        shutdown_tasks = set()
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver",
                    headers={"Authorization": "Bearer b2-synthetic-admin-token"}) as client:
                visible = await client.get("/api/v1/accounts/qd92")
                assert visible.status_code == 200, "fixture administrator cannot access its synthetic account"
                accepted = await client.post("/api/v1/system/shutdown", json={"confirm": True})
                assert accepted.status_code == 202 and accepted.json()["stopping"] is True
                shutdown_tasks = {task for task in asyncio.all_tasks() - baseline_tasks
                                  if task.get_name() == "system-shutdown"}
                await asyncio.wait_for(publication.entered.wait(), 5)
                assert store_usable(agent.store) and not lease_available(parent)
                response = await client.post("/api/v1/accounts/qd92/start", json={})
                with suppress(TimeoutError):
                    await asyncio.wait_for(runtime_started.wait(), .2)
                assert not runtime_started.is_set(), f"non-Bus account start launched runtime during shutdown pending (HTTP {response.status_code})"
                assert response.status_code == 503
                assert response.json()["code"] == "NOT_READY"
                assert response.json()["error"]["reason"] == "draining"
                assert response.headers["X-QT-Api-Version"] == agent.cfg.api.api_version
        finally:
            # 若 RED 已启动本例假 runtime，先取消本例账号任务，再允许 Stop 关闭 Store。
            account_task = agent.accounts.tasks.get("qd92")
            if account_task is not None and not account_task.done():
                account_task.cancel()
            release_runtime.set()
            if account_task is not None:
                await asyncio.gather(account_task, return_exceptions=True)
            publication.release.set()
            if store_usable(agent.store):
                await agent.stop(wait_s=5)
            await asyncio.wait_for(asyncio.gather(*shutdown_tasks, return_exceptions=True), 5)
    asyncio.run(scenario())


def test_a3_main_pending_shutdown_keeps_supervising_until_stopped_and_exits(agent, tmp_path, monkeypatch):
    """真实 stop 先返回 pending 后完成，同一次生产 hook 必须最终让 server 退出。"""
    from qtrade_agent import main as entry
    import uvicorn

    servers = []
    original_stop = agent.stop

    class NoSocketServer:
        def __init__(self, config):
            self.should_exit = False
            servers.append(self)

        def run(self):
            async def scenario():
                parent = institution(agent, tmp_path)
                acquire_lease(parent)
                barrier = PublicationBarrier(asyncio.get_running_loop())
                gateway = MemoryGateway("xj_dir_v1")
                monkeypatch.setattr(gateway, "upload", barrier.upload)
                monkeypatch.setattr(parent.publisher, "client", lambda path: gateway)
                pending_observed = asyncio.Event()

                async def short_budget_stop(*, wait_s=125.0):
                    # 仅缩短真实调用的等待预算；原报告原样返回，绝不手造 StopReport。
                    report = await original_stop(wait_s=min(wait_s, .02))
                    if report_field(report, "phase") != "STOPPED":
                        pending_observed.set()
                    return report

                monkeypatch.setattr(agent, "stop", short_budget_stop)
                hook = asyncio.create_task(agent.shutdown_hook())
                try:
                    await asyncio.wait_for(barrier.entered.wait(), 5)
                    await asyncio.wait_for(pending_observed.wait(), 5)
                    assert not self.should_exit, "production hook exited while real stop was still pending"
                    assert store_usable(agent.store) and not lease_available(parent)
                    barrier.release.set()
                    # 只观察原受管任务，不发第二次人工 shutdown/stop 来帮助 hook 完成。
                    await asyncio.wait_for(asyncio.shield(agent._stop_task), 5)
                    await asyncio.wait_for(asyncio.shield(hook), 5)
                    assert agent._stop_phase == "STOPPED" and not store_usable(agent.store)
                    assert self.should_exit, "production hook abandoned supervision after pending: real stop reached STOPPED but server never received should_exit"
                finally:
                    barrier.release.set()
                    if agent._stop_task is not None:
                        await asyncio.wait_for(asyncio.shield(agent._stop_task), 5)
                    await asyncio.wait_for(asyncio.gather(hook, return_exceptions=True), 5)
            asyncio.run(scenario())

    monkeypatch.setattr(entry, "build", lambda *args, **kwargs: (agent, object()))
    monkeypatch.setattr(entry, "_attach_screen", lambda *args: None)
    monkeypatch.setattr(entry, "install_log_masking", lambda: None)
    monkeypatch.setattr(uvicorn, "Server", NoSocketServer)
    entry.main(["--config", str(tmp_path / "absent.toml"), "--db", ":memory:"])
    assert len(servers) == 1
