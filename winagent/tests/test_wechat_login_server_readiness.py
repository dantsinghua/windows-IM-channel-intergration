"""The login read server may outlive a status poll but not the owning attempt."""

import asyncio

import pytest

from qtrade_winagent import wechat as module
from qtrade_winagent.config import WechatConfig
from qtrade_winagent.fakes import FakeWeChat
from qtrade_winagent.wechat import LoginSession, WeChatSession


def login_with_valid_keys(**backend_kwargs):
    backend = FakeWeChat(wxid="wxid_synthetic", img_key=True, data_key=True, **backend_kwargs)
    session = WeChatSession(backend, WechatConfig(enabled=True))
    session.session = LoginSession("fixture-login", "wx01", phase="keytry", wxid="wxid_synthetic")
    return session, backend


async def test_reader_failure_with_valid_keys_is_reported_as_read_failure():
    session, backend = login_with_valid_keys(serve_fails=True)
    try:
        status = await session.poll()
        assert status["login_session_id"] == "fixture-login"
        assert status["key"]["data_key"] and status["key"]["img_key"] and status["key"]["ok"]
        assert status["phase"] != "ready" and not status["just_became_ready"]
        assert backend.calls.count("chatlog_serve") == 1
        assert status["state_code"] == "WECHAT_READ_FAILED"
    finally:
        await session.close()


@pytest.fixture
def pending_reader(monkeypatch):
    session, backend = login_with_valid_keys()
    entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    start = backend.chatlog_serve

    async def blocked_start():
        pid = await start()
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return pid

    class PollClock:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def wait_for(self, waiter, timeout):
            if timeout == 8.0 and not release.is_set():
                await asyncio.wait_for(entered.wait(), 2)
                waiter.cancel()
                raise TimeoutError()
            return await asyncio.wait_for(waiter, 2)

    monkeypatch.setattr(backend, "chatlog_serve", blocked_start)
    monkeypatch.setattr(module, "asyncio", PollClock())
    return session, backend, release, cancelled


async def test_short_status_poll_reports_pending_without_restarting_owned_reader(pending_reader):
    session, backend, release, cancelled = pending_reader
    try:
        first = await session.poll()
        assert first["phase"] == "keytry" and not first["just_became_ready"]
        assert (await session.poll())["login_session_id"] == first["login_session_id"]
        assert backend.calls.count("chatlog_serve") == 1 and not cancelled.is_set()

        release.set()

        async def observe_readiness():
            while True:
                state = await session.poll()
                if state["phase"] == "ready":
                    return state
                await asyncio.sleep(0)

        ready = await asyncio.wait_for(observe_readiness(), 2)
        assert ready["just_became_ready"] is True
        assert (await session.poll())["just_became_ready"] is False
        assert backend.calls.count("chatlog_serve") == 1
    finally:
        release.set()
        await session.close()


async def test_cancelling_attempt_cleans_pending_reader_without_logging_out(pending_reader):
    session, backend, release, cancelled = pending_reader
    try:
        before = await session.poll()
        rejected = await session.login_cancel(login_session_id="other-attempt")
        assert rejected["cancelled"] is False and not cancelled.is_set()

        cancel = await session.login_cancel(login_session_id=before["login_session_id"])
        assert cancel["cancelled"] is True
        await asyncio.wait_for(cancelled.wait(), 2)

        async def reader_stopped():
            while backend.chatlog_pid is not None:
                await asyncio.sleep(0)

        await asyncio.wait_for(reader_stopped(), 2)
        status = await session.poll()
        assert status["phase"] == "idle" and not status.get("just_became_ready")
        assert backend.key_state()["ok"] is True
        assert not any(call.startswith("logout:") for call in backend.calls)
    finally:
        release.set()
        await session.close()
