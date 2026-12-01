"""Heartbeat liveness while a user pipe is receiving ordinary traffic."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from qtrade_winagent.backends import PipeFrame
from qtrade_winagent.config import IpcConfig
from qtrade_winagent.pipe import HEARTBEAT_ID, PING, UserAgentLink
from qtrade_winagent.win import pipes


async def test_heartbeat_remains_periodic_while_inbound_frames_are_queued():
    frame_count = 60
    drained = asyncio.Event()
    closed = asyncio.Event()

    class Conn:
        received = 0
        heartbeats = []

        def inbound_ready(self):
            return self.received < frame_count

        async def recv(self):
            if self.received == frame_count:
                await closed.wait()
                return None
            await asyncio.sleep(0.003)
            self.received += 1
            if self.received == frame_count:
                drained.set()
            return PipeFrame(id=HEARTBEAT_ID, ok=True)

        async def send(self, frame):
            if frame.method == PING:
                self.heartbeats.append(self.received)

        async def close(self):
            closed.set()

    conn = Conn()
    link = UserAgentLink(
        None, IpcConfig(heartbeat_s=0.02), pipe_name="fixture",
        session_id="fixture", user_sid="", version="1.0", pid=42, modules=(),
    )
    link.conn = conn
    runner = asyncio.create_task(link.run())
    try:
        await asyncio.wait_for(drained.wait(), 2)
        assert any(0 < received < frame_count for received in conn.heartbeats)
    finally:
        await link.stop()
        await asyncio.wait_for(runner, 2)


async def test_native_user_client_opens_pipe_for_cancellable_duplex_io(monkeypatch):
    kernel = SimpleNamespace(
        GENERIC_READ=0x80000000, GENERIC_WRITE=0x40000000, OPEN_EXISTING=3,
        FILE_FLAG_OVERLAPPED=0x40000000, CreateFile=Mock(return_value=object()),
    )
    monkeypatch.setitem(sys.modules, "win32file", kernel)
    monkeypatch.setattr(pipes, "require_windows", lambda _: None)

    conn = await pipes.WinPipeBackend().connect("fixture")

    assert kernel.CreateFile.call_args.args[5] & kernel.FILE_FLAG_OVERLAPPED
    assert conn._overlapped


async def test_blocked_heartbeat_releases_reader_to_reconnect():
    cancelled = asyncio.Event()

    class Conn:
        def inbound_ready(self):
            return False

        async def send(self, frame):
            assert frame.method == PING
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    link = UserAgentLink(
        None, IpcConfig(heartbeat_s=0.02), pipe_name="fixture",
        session_id="fixture", user_sid="", version="1.0", pid=42, modules=(),
    )
    link.conn = Conn()
    await asyncio.wait_for(link.run(), 0.5)
    assert cancelled.is_set()
