"""Session IPC can read independently of a blocked heartbeat write."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from qtrade_winagent.backends import PipeFrame
from qtrade_winagent.config import IpcConfig
from qtrade_winagent.pipe import HEARTBEAT_ID, PING, UserAgentLink
from qtrade_winagent.session_lifecycle import SessionLifecycle
from qtrade_winagent.win.pipes import WinPipeConn


def fixture_link(conn, *, heartbeat_s=0.15, **timing):
    link = UserAgentLink(
        None, IpcConfig(heartbeat_s=heartbeat_s), pipe_name="fixture",
        session_id="fixture", user_sid="", version="1.0", pid=42, modules=(), **timing,
    )
    link.conn = conn
    return link


async def test_reader_consumes_request_while_heartbeat_write_is_backpressured():
    heartbeat_started = asyncio.Event()
    request_handled = asyncio.Event()
    heartbeat_sent = asyncio.Event()
    response_sent = asyncio.Event()
    closed = asyncio.Event()

    class BackpressuredConn:
        delivered = False

        def inbound_ready(self):
            return heartbeat_started.is_set() and not self.delivered

        async def recv(self):
            await heartbeat_started.wait()
            if self.delivered:
                await closed.wait()
                return None
            self.delivered = True
            return PipeFrame(id=42, method="fixture.echo", params={"value": 7})

        async def send(self, frame):
            if frame.id == HEARTBEAT_ID and frame.method == PING:
                heartbeat_started.set()
                # The writer frees its buffer only once the independent reader has
                # dispatched the request that arrived while the write was pending.
                await request_handled.wait()
                heartbeat_sent.set()
                return
            assert frame.id == 42 and frame.ok and frame.result == {"value": 7}
            response_sent.set()

        async def close(self):
            closed.set()

    link = fixture_link(BackpressuredConn())

    async def echo(params):
        request_handled.set()
        return params

    link.on("fixture.echo", echo)
    runner = asyncio.create_task(link.run())
    try:
        await asyncio.wait_for(asyncio.gather(heartbeat_sent.wait(), response_sent.wait()), 0.75)
        assert not runner.done()
    finally:
        await link.stop()
        await asyncio.wait_for(runner, 1)


async def test_native_overlapped_reader_never_calls_synchronous_peek(monkeypatch):
    peek = Mock(side_effect=AssertionError("overlapped read must never call PeekNamedPipe"))
    monkeypatch.setitem(sys.modules, "win32pipe", SimpleNamespace(PeekNamedPipe=peek))
    conn = WinPipeConn(object(), peer_sid=None, overlapped=True)
    recv = AsyncMock(return_value=None)
    monkeypatch.setattr(conn, "recv", recv)
    monkeypatch.setattr(conn, "send", AsyncMock())
    monkeypatch.setattr(conn, "close", AsyncMock())
    link = fixture_link(conn)
    try:
        await asyncio.wait_for(link.run(), 0.75)
        recv.assert_awaited_once()
        peek.assert_not_called()
    finally:
        await link.stop()


async def test_heartbeat_timeout_cancels_blocked_read_and_closes_connection():
    read_started = asyncio.Event()
    read_cancelled = asyncio.Event()
    write_cancelled = asyncio.Event()
    closed = asyncio.Event()

    class StalledNativeConn:
        async_reads = True

        def inbound_ready(self):
            return False

        async def recv(self):
            read_started.set()
            try:
                await asyncio.Future()
            finally:
                read_cancelled.set()

        async def send(self, frame):
            assert frame.id == HEARTBEAT_ID and frame.method == PING
            try:
                await read_started.wait()
                await asyncio.Future()
            finally:
                write_cancelled.set()

        async def close(self):
            closed.set()

    link = fixture_link(StalledNativeConn())
    await asyncio.wait_for(SessionLifecycle.run(SimpleNamespace(link=link)), 0.75)

    assert read_started.is_set() and read_cancelled.is_set()
    assert write_cancelled.is_set()
    assert closed.is_set() and link.conn is None


async def test_native_heartbeat_without_ack_closes_even_if_the_write_succeeded():
    now_ms = 0
    closed = asyncio.Event()

    class SilentNativeConn:
        async_reads = True

        def inbound_ready(self):
            return False

        async def recv(self):
            await asyncio.Future()

        async def send(self, frame):
            nonlocal now_ms
            assert frame.id == HEARTBEAT_ID and frame.method == PING
            now_ms = IpcConfig().offline_after_s * 1000

        async def close(self):
            closed.set()

    link = fixture_link(SilentNativeConn(), heartbeat_s=0.02, heartbeat_clock=lambda: now_ms)
    try:
        await asyncio.wait_for(SessionLifecycle.run(SimpleNamespace(link=link)), 0.75)
        assert now_ms > 0
        assert closed.is_set() and link.conn is None
    finally:
        await link.stop()


async def test_native_ack_deadline_ignores_wall_clock_jumps_but_expires_on_elapsed_time():
    wall_ms = elapsed_ms = beats = 0
    closed = asyncio.Event()

    class NativeConn:
        async_reads = True

        async def recv(self):
            await asyncio.Future()

        async def send(self, frame):
            nonlocal wall_ms, elapsed_ms, beats
            assert frame.id == HEARTBEAT_ID and frame.method == PING
            beats += 1
            if beats == 1:
                wall_ms += 3_600_000
            elif beats == 2:
                wall_ms -= 7_200_000
            elif beats == 3:
                elapsed_ms += IpcConfig().offline_after_s * 1000

        async def close(self):
            closed.set()

    link = fixture_link(NativeConn(), heartbeat_s=0.02, clock=lambda: wall_ms,
                        heartbeat_clock=lambda: elapsed_ms)
    try:
        await asyncio.wait_for(SessionLifecycle.run(SimpleNamespace(link=link)), 1)
        assert beats == 3
        assert closed.is_set() and link.conn is None
    finally:
        await link.stop()


async def test_old_reader_exit_keeps_a_replacement_connection_open():
    reading = asyncio.Event()
    old_reader_exits = asyncio.Event()

    async def receive():
        reading.set()
        await old_reader_exits.wait()
        return None

    old = SimpleNamespace(async_reads=True, recv=receive, send=AsyncMock(), close=AsyncMock())
    replacement = SimpleNamespace(close=AsyncMock())
    link = fixture_link(old)
    old_run = asyncio.create_task(SessionLifecycle.run(SimpleNamespace(link=link)))
    try:
        await asyncio.wait_for(reading.wait(), 1)
        await link.stop()
        link.conn = replacement
        old_reader_exits.set()
        await asyncio.wait_for(old_run, 1)

        old.close.assert_awaited_once()
        assert link.conn is replacement
        replacement.close.assert_not_called()
    finally:
        old_reader_exits.set()
        await link.stop()
        await asyncio.wait_for(old_run, 1)
