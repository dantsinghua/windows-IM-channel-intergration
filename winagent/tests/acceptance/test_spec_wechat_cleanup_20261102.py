"""R6-120 C1/W1 independent behavior gates; all process effects are fake."""
from __future__ import annotations

import asyncio
import threading
from dataclasses import replace

import httpx
import pytest

from qtrade_winagent.config import WechatConfig
from qtrade_winagent.errors import WaError
from qtrade_winagent.fakes import FakeWeChat
from qtrade_winagent.wechat import WeChatSession


class ControlledWeChat(FakeWeChat):
    """Only the external process/probe boundary is controlled here."""

    def __init__(self):
        super().__init__()
        self.running_pid = 5101
        self.logged_in = True
        self.wxid = "wxid_isolated_b2"
        self.fail_chatlog_stop = False
        self.block_probe = False
        self.probe_entered = asyncio.Event()
        self.probe_release = threading.Event()
        self.probe_release.set()
        self.narrator_stopped = asyncio.Event()
        self.loop = asyncio.get_running_loop()

    def key_state(self):
        if self.block_probe:
            self.loop.call_soon_threadsafe(self.probe_entered.set)
            if not self.probe_release.wait(5):
                raise RuntimeError("test probe barrier was not released")
        return super().key_state()

    async def chatlog_stop(self):
        if self.fail_chatlog_stop:
            raise OSError("isolated chatlog stop denied")
        await super().chatlog_stop()

    async def narrator_stop(self):
        result = await super().narrator_stop()
        if result:
            self.narrator_stopped.set()
        return result


@pytest.fixture
async def session_pair():
    backend = ControlledWeChat()
    session = WeChatSession(backend, WechatConfig(enabled=True, narrator_ritual="always"))
    yield session, backend
    backend.probe_release.set()
    backend.fail_chatlog_stop = False
    backend.narrator_unkillable = False
    await session.close()


async def start(session, attempt="attempt-old"):
    return await session.login_start(account_id="wx91", login_session_id=attempt)


async def test_old_cancel_cannot_cancel_new_start_before_inner_task_runs(session_pair):
    session, backend = session_pair
    await start(session)
    await session.login_cancel(login_session_id="attempt-old")
    # FIFO runnable tasks put stale cancel after public start, before its child.
    new_start = asyncio.create_task(start(session, "attempt-new"))
    stale_cancel = asyncio.create_task(session.login_cancel(login_session_id="attempt-old"))
    started, cancelled = await asyncio.gather(new_start, stale_cancel, return_exceptions=True)
    assert isinstance(started, dict), f"stale cancellation interrupted new reservation: {started!r}"
    assert started["login_session_id"] == "attempt-new"
    assert session.login_status()["login_session_id"] == "attempt-new"
    assert backend.narrator_running(), f"new reservation lost its resource: {cancelled!r}"


async def test_active_poll_cancel_cleans_narrator_without_another_poll(session_pair):
    session, backend = session_pair
    await start(session)
    backend.block_probe = True
    backend.probe_release.clear()
    poll = asyncio.create_task(session.poll())
    try:
        await asyncio.wait_for(backend.probe_entered.wait(), 2)
        await session.login_cancel(login_session_id="attempt-old")
        backend.probe_release.set()
        await asyncio.gather(poll, return_exceptions=True)
        try:
            await asyncio.wait_for(backend.narrator_stopped.wait(), 2)
        except asyncio.TimeoutError:
            pytest.fail("cancelled active poll left owned Narrator alive with zero subsequent polls")
        assert backend.chatlog_pid is None
        assert backend.logged_in is True
    finally:
        backend.probe_release.set()
        await asyncio.gather(poll, return_exceptions=True)


async def test_chatlog_failure_does_not_skip_narrator_cleanup(session_pair):
    session, backend = session_pair
    await start(session)
    backend.chatlog_pid = 5303
    backend.fail_chatlog_stop = True
    try:
        await session.login_cancel(login_session_id="attempt-old")
    except WaError:
        pass  # A failure receipt is allowed; skipping the other resource is not.
    assert not backend.narrator_running(), "chatlog failure bypassed independent Narrator cleanup"
    assert backend.chatlog_pid == 5303
    assert backend.logged_in is True


async def test_failed_narrator_cleanup_remains_visible_in_readonly_snapshot(session_pair):
    session, backend = session_pair
    await start(session)
    backend.narrator_unkillable = True
    await session.login_cancel(login_session_id="attempt-old")
    status = session.login_status()
    assert status.get("cleanup_pending") is True, f"owned live resource lost pending state: {status!r}"
    assert backend.narrator_running()


async def test_close_cleans_narrator_without_logging_out_wechat(session_pair):
    session, backend = session_pair
    await start(session)
    await session.close()
    assert not backend.narrator_running(), "close returned while owned Narrator remained alive"
    assert backend.logged_in is True
    assert backend.running_pid == 5101


@pytest.mark.parametrize("mode", ["auto", "skip"])
async def test_existing_nonritual_modes_never_start_narrator(mode):
    backend = ControlledWeChat()
    session = WeChatSession(backend, WechatConfig(enabled=True, narrator_ritual=mode))
    try:
        await start(session)
        await session.login_cancel(login_session_id="attempt-old")
        assert "narrator_start" not in backend.calls
        assert backend.logged_in is True
    finally:
        await session.close()


async def test_disabled_mode_rejects_start_without_acquiring_resources():
    backend = ControlledWeChat()
    session = WeChatSession(backend, WechatConfig(enabled=False))
    try:
        with pytest.raises(WaError) as error:
            await start(session)
        assert error.value.reason == "wechat_disabled"
        assert backend.narrator_pid is None and backend.chatlog_pid is None
    finally:
        await session.close()


@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_late_native_acquisition_preserves_complete_target(tmp_path, monkeypatch, cancel_count):
    from qtrade_winagent.win import narrator, wechat as native

    entered, completed = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    target = {"pid": 5202, "created": "2026-11-02T00:00:00+00:00",
              "exe": "c:\\windows\\system32\\narrator.exe",
              "sid": "S-1-5-21-1111-2222-3333-1001", "session_id": 7}

    def launch_owned():
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(5):
            raise RuntimeError("test launch barrier was not released")
        loop.call_soon_threadsafe(completed.set)
        return dict(target)

    # OS calls are fake; the production acquisition coroutine remains real.
    monkeypatch.setattr(native, "require_windows", lambda *args: None)
    monkeypatch.setattr(narrator, "scoped_processes", lambda: [])
    monkeypatch.setattr(narrator, "start_owned", launch_owned)
    backend = native.WinWeChat(chatlog_work_dir=str(tmp_path / "chatlog"), temp_dir=str(tmp_path))
    task = asyncio.create_task(backend.narrator_start())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for _ in range(cancel_count):
            task.cancel()
            # Explicit event-loop barrier permits each cancellation to be delivered.
            turn = loop.create_future()
            loop.call_soon(turn.set_result, None)
            await turn
        release.set()
        await asyncio.wait_for(completed.wait(), 2)
        await asyncio.gather(task, return_exceptions=True)
        assert backend.narrator_stop_target() == target, "late acquired process lost its complete cleanup identity"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_svc_failed_cleanup_keeps_pending_receipt(rig_with_user):
    rig = rig_with_user
    rig.user_agent.wechat._cfg = replace(rig.deps.cfg.wechat, narrator_ritual="always")
    rig.wechat.narrator_unkillable = True
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rig.app), base_url="http://isolated.test",
                                headers={"Authorization": "Bearer agent-token-for-tests"}) as client:
        begun = await client.post("/wa/v1/wechat/login/start",
                                  json={"account_id": "wx91", "login_session_id": "attempt-svc"})
        assert begun.status_code == 202
        response = await client.post("/wa/v1/wechat/login/cancel", json={"login_session_id": "attempt-svc"})
        assert response.status_code == 200
        assert response.json().get("cleanup_pending") is True, "svc dropped pending when no trusted takeover was available"
        assert rig.wechat.narrator_running()


async def test_console_status_is_readonly_during_pending_cleanup(rig_with_user):
    rig = rig_with_user
    rig.user_agent.wechat._cfg = replace(rig.deps.cfg.wechat, narrator_ritual="always")
    await start(rig.user_agent.wechat)
    rig.wechat.narrator_unkillable = True
    await rig.user_agent.wechat.login_cancel(login_session_id="attempt-old")
    before = list(rig.wechat.calls)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rig.app), base_url="http://isolated.test",
                                headers={"Authorization": "Bearer console-token-for-tests"}) as client:
        response = await client.get("/wa/v1/wechat/login/status")
    assert response.status_code == 200
    assert rig.wechat.calls == before, "console status advanced or cleaned a pending attempt"
    assert rig.wechat.narrator_running()
