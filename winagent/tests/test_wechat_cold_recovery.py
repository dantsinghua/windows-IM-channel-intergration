"""Cold Chatlog startup must stay independent of authenticated status polling."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from qtrade_winagent import wechat as wechat_module
from qtrade_winagent.config import WechatConfig
from qtrade_winagent.fakes import FakeWeChat
from qtrade_winagent.wechat import WeChatSession
from qtrade_winagent.win import wechat as native_wechat

from tests.conftest import CONSOLE_TOKEN, attach_user_agent, build_rig, client


@pytest.mark.asyncio
async def test_status_replies_during_background_start_and_coalesces_requests(tmp_path):
    rig = build_rig(tmp_path, wechat_enabled=True)
    backend = rig.wechat
    backend.wxid = "wxid_synthetic"
    backend.img_key = backend.data_key = True
    original_serve = backend.chatlog_serve
    entered = asyncio.Event()
    release = asyncio.Event()
    ready = asyncio.Event()
    starts = 0

    async def slow_serve():
        nonlocal starts
        starts += 1
        entered.set()
        await release.wait()
        pid = await original_serve()
        ready.set()
        return pid

    backend.chatlog_serve = slow_serve
    agent = await attach_user_agent(rig)
    path = "/wa/v1/wechat/status"

    try:
        async with client(rig) as http:
            first = asyncio.create_task(http.get(path))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                response = await asyncio.wait_for(asyncio.shield(first), timeout=1)
                assert response.status_code == 200
                assert response.json()["chatlog"]["running"] is False
                replies = await asyncio.wait_for(asyncio.gather(*(http.get(path) for _ in range(4))), timeout=2)
                assert all(r.status_code == 200 and r.json()["chatlog"]["running"] is False for r in replies)
                assert starts == 1

                release.set()
                await asyncio.wait_for(ready.wait(), timeout=2)
                response = await http.get(path)
                assert response.status_code == 200
                assert response.json()["chatlog"]["running"] is True
                assert starts == 1
            finally:
                release.set()
                await asyncio.gather(first, return_exceptions=True)
    finally:
        await agent.stop()
        await asyncio.gather(*rig._tasks, return_exceptions=True)
        await rig.deps.hub.stop()
        rig.db.close()


@pytest.mark.asyncio
async def test_chatlog_starting_process_is_not_reported_ready_before_http():
    backend = FakeWeChat(chatlog_pid=5304, chatlog_mode="server", chatlog_http_ok=False)
    session = WeChatSession(backend, WechatConfig(enabled=True))

    cold = await session.read_status()
    assert cold["chatlog"]["running"] is False

    backend.chatlog_http_ok = True
    ready = await session.read_status()
    assert ready["chatlog"]["running"] is True


@pytest.mark.asyncio
async def test_recovery_budget_allows_synthetic_cold_start_longer_than_five_seconds(monkeypatch):
    backend = FakeWeChat(wxid="wxid_synthetic", img_key=True, data_key=True)
    session = WeChatSession(backend, WechatConfig(enabled=True))
    readiness_delay_s = 6

    class ColdStartClock:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def wait_for(self, pending, timeout):
            if timeout is not None and timeout < readiness_delay_s:
                pending.cancel()
                raise TimeoutError
            return await asyncio.wait_for(pending, timeout=2)

    monkeypatch.setattr(wechat_module, "asyncio", ColdStartClock())
    try:
        assert await session.ensure_server() is True
        assert backend.calls.count("chatlog_serve") == 1
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_native_readiness_accepts_own_listener_after_six_seconds(tmp_path, monkeypatch):
    backend = native_wechat.WinWeChat(chatlog_work_dir=str(tmp_path))
    process = SimpleNamespace(pid=5404, returncode=None)
    elapsed_s = 0.0

    class ColdStartClock:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        def get_running_loop(self):
            return SimpleNamespace(time=lambda: elapsed_s)

    async def spawn_owned(_args, _log_path):
        nonlocal elapsed_s
        elapsed_s = 6.0
        return process

    monkeypatch.setattr(native_wechat, "asyncio", ColdStartClock())
    monkeypatch.setattr(native_wechat, "require_windows", lambda *_: None)
    monkeypatch.setattr(backend, "_reserve_start", lambda _mode: None)
    monkeypatch.setattr(backend, "_prepare_server", lambda: "synthetic-chatlog.exe")
    monkeypatch.setattr(backend, "_spawn_owned", spawn_owned)
    monkeypatch.setattr(backend, "_server_listener_state", lambda: ("occupied", process.pid))
    monkeypatch.setattr(backend, "_server_process_matches", lambda pid: pid == process.pid)
    monkeypatch.setattr(backend, "_chatlog_server_healthy", lambda timeout: timeout > 0)

    assert await backend.chatlog_serve() == process.pid


@pytest.mark.asyncio
async def test_failed_cold_start_preserves_thirty_second_recovery_throttle():
    backend = FakeWeChat(wxid="wxid_synthetic", img_key=True, data_key=True, serve_fails=True)
    now_ms = 0
    session = WeChatSession(backend, WechatConfig(enabled=True), clock=lambda: now_ms)
    try:
        assert await session.ensure_server() is False
        backend.serve_fails = False
        now_ms = 29_999
        assert await session.ensure_server() is False
        assert backend.calls.count("chatlog_serve") == 1

        now_ms = 30_000
        assert await session.ensure_server() is True
        assert backend.calls.count("chatlog_serve") == 2
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["logout", "disable"])
async def test_explicit_stop_waits_for_owned_cold_start_cleanup(tmp_path, action):
    rig = build_rig(tmp_path, wechat_enabled=True)
    backend = rig.wechat
    backend.wxid = "wxid_synthetic"
    backend.running_pid = 5101
    backend.img_key = backend.data_key = True
    original_serve = backend.chatlog_serve
    original_stop = backend.chatlog_stop
    entered = asyncio.Event()
    release_start = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    start_cancelled = asyncio.Event()

    async def slow_serve():
        pid = await original_serve()
        entered.set()
        try:
            await release_start.wait()
        except asyncio.CancelledError:
            start_cancelled.set()
            raise
        return pid

    async def slow_stop():
        cleanup_started.set()
        await release_cleanup.wait()
        await original_stop()

    backend.chatlog_serve = slow_serve
    backend.chatlog_stop = slow_stop
    agent = await attach_user_agent(rig)
    try:
        async with client(rig) as collector, client(rig, token=CONSOLE_TOKEN) as console:
            assert (await collector.get("/wa/v1/wechat/status")).status_code == 200
            await asyncio.wait_for(entered.wait(), timeout=2)
            stop_request = (collector.post("/wa/v1/wechat/logout") if action == "logout"
                            else console.put("/wa/v1/settings/wechat", json={"enabled": False}))
            stopping = asyncio.create_task(stop_request)
            try:
                await asyncio.wait_for(cleanup_started.wait(), timeout=2)
                assert start_cancelled.is_set()
                assert not stopping.done()
                assert not any(call.startswith("logout:") for call in backend.calls)

                release_cleanup.set()
                response = await asyncio.wait_for(asyncio.shield(stopping), timeout=2)
                assert response.status_code == 200
                assert backend.chatlog_pid is None
                logouts = [i for i, call in enumerate(backend.calls) if call.startswith("logout:")]
                assert len(logouts) == 1
                assert backend.calls.index("chatlog_stop") < logouts[0]
                if action == "disable":
                    assert agent.cfg.wechat.enabled is False
            finally:
                release_start.set()
                release_cleanup.set()
                await asyncio.gather(stopping, return_exceptions=True)
    finally:
        release_start.set()
        release_cleanup.set()
        await agent.stop()
        await asyncio.gather(*rig._tasks, return_exceptions=True)
        await rig.deps.hub.stop()
        rig.db.close()
