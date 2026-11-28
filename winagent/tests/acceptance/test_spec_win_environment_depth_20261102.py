"""W3/W4 full call-chain and failure ownership gates, synthetic I/O only."""
import asyncio
import builtins

import pytest

from qtrade_winagent.win import wechat as native
from tests.test_wechat_chatlog_recycle_r6118 import serving, UPTIME_LIMIT_MS


@pytest.mark.parametrize("known_bytes,known_files,uptime,reason", [
    (None, None, False, None), (0, 0, False, None),
    (None, None, True, "max_uptime"), (1, 1, False, "min_free"),
])
async def test_recycle_preserves_unknown_scan_and_independent_uptime(monkeypatch, known_bytes, known_files, uptime, reason):
    backend, session, clock = await serving()
    facts = {"running": True, "mode": "server", "owned": True,
             "copy_bytes": known_bytes, "copy_files": known_files,
             "scan_complete": False, "scan_errors": 2, "temp_free_bytes": 1, "temp_volume": "fixture"}
    monkeypatch.setattr(backend, "chatlog_recycle_facts", lambda: dict(facts))
    if uptime:
        clock.advance(UPTIME_LIMIT_MS)
    try:
        outcome = await session.maintain()
        if reason is None:
            assert outcome is None and "chatlog_stop" not in backend.calls
        else:
            assert outcome["recycled"] and outcome["reason"] == reason
            assert outcome.get("scan_complete") is False and outcome.get("scan_errors") == 2
            assert outcome["copy_bytes"] is known_bytes if known_bytes is None else outcome["copy_bytes"] == known_bytes
            assert outcome.get("copy_files") == known_files
    finally:
        await session.close()


@pytest.mark.parametrize("failure", ["write", "flush", "short"])
def test_log_io_failure_counts_loss_throttles_and_preserves_prefix(tmp_path, monkeypatch, failure):
    path = tmp_path / "active.log"
    path.write_bytes(b"old\n")
    clock = [0.0]
    writes = []
    real_open = builtins.open

    class File:
        def __init__(self):
            self.inner = real_open(path, "ab", buffering=0)

        @property
        def closed(self):
            return self.inner.closed

        def tell(self):
            return self.inner.tell()

        def write(self, data):
            writes.append(data)
            if failure == "write":
                raise OSError(28, "synthetic full")
            if failure == "short":
                return self.inner.write(data[:1])
            return self.inner.write(data)

        def flush(self):
            if failure == "flush":
                raise OSError(28, "synthetic flush full")
            return self.inner.flush()

        def close(self):
            self.inner.close()

    monkeypatch.setattr(builtins, "open", lambda name, *a, **kw: File() if str(name) == str(path) else real_open(name, *a, **kw))
    monkeypatch.setattr(native.time, "monotonic", lambda: clock[0])
    sink = native._LogSink(str(path), max_bytes=64, backups=2)
    for _ in range(20):
        sink.write(b"line\n")
    sink.close()
    assert path.read_bytes().startswith(b"old\n")
    assert len(writes) == 1, "failed I/O must not be retried on every child line"
    assert getattr(sink, "discarded_bytes", 0) >= 19 * 5
    assert getattr(sink, "discarded_lines", 0) >= 19


def test_log_close_failure_does_not_forget_live_writer_or_open_another(tmp_path, monkeypatch):
    path = tmp_path / "active.log"
    path.write_bytes(b"old\n")
    clock = [0.0]
    release = [False]
    opened = []
    real_open = builtins.open

    class File:
        def __init__(self):
            self.inner = real_open(path, "ab", buffering=0)
            opened.append(self)

        @property
        def closed(self):
            return self.inner.closed

        def tell(self):
            return self.inner.tell()

        def write(self, data):
            return self.inner.write(data)

        def flush(self):
            return self.inner.flush()

        def close(self):
            if not release[0]:
                raise OSError("synthetic close failure still open")
            self.inner.close()

    monkeypatch.setattr(builtins, "open", lambda name, *a, **kw: File() if str(name) == str(path) else real_open(name, *a, **kw))
    monkeypatch.setattr(native.time, "monotonic", lambda: clock[0])
    sink = native._LogSink(str(path), max_bytes=4, backups=2)
    try:
        for _ in range(10):
            sink.write(b"new\n")
        assert path.read_bytes() == b"old\n"
        assert len(opened) == 1
        release[0] = True
        clock[0] = 5.1
        sink.write(b"new\n")
        sink.close()
        assert all(item.closed for item in opened)
        assert path.read_bytes() == b"new\n"
        assert (tmp_path / "active.log.1").read_bytes() == b"old\n"
    finally:
        release[0] = True
        for item in opened:
            item.close()


class Stream:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.waiting = asyncio.Event()

    async def readline(self):
        if self.queue.empty():
            self.waiting.set()
        return await self.queue.get()


async def test_two_pumps_never_write_same_log_before_old_eof(tmp_path):
    path = str(tmp_path / "active.log")
    old, new = Stream(), Stream()
    old.queue.put_nowait(b"old-writer\n")
    first = asyncio.create_task(native._pump_redacted(old, path))
    second = None
    try:
        await asyncio.wait_for(old.waiting.wait(), 2)
        new.queue.put_nowait(b"must-discard-while-old-active\n")
        second = asyncio.create_task(native._pump_redacted(new, path))
        await asyncio.wait_for(new.waiting.wait(), 2)
        assert (tmp_path / "active.log").read_bytes() == b"old-writer\n"
        old.queue.put_nowait(b"")
        await asyncio.wait_for(first, 2)
        new.queue.put_nowait(b"new-after-eof\n")
        new.queue.put_nowait(b"")
        await asyncio.wait_for(second, 2)
        assert (tmp_path / "active.log").read_bytes() == b"old-writer\nnew-after-eof\n"
    finally:
        old.queue.put_nowait(b"")
        new.queue.put_nowait(b"")
        await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)


async def test_startup_rotation_cannot_race_existing_pump_writer(tmp_path):
    path = tmp_path / "active.log"
    stream = Stream()
    stream.queue.put_nowait(b"old-protected-content\n")
    task = asyncio.create_task(native._pump_redacted(stream, str(path)))
    try:
        await asyncio.wait_for(stream.waiting.wait(), 2)
        before = path.read_bytes()
        assert native.rotate_oversized_log(str(path), 8, 2) is False
        assert path.read_bytes() == before
    finally:
        stream.queue.put_nowait(b"")
        await asyncio.gather(task)


def test_log_failure_diagnostic_is_throttled_nonrecursive_and_safe(tmp_path, monkeypatch):
    path = tmp_path / "active.log"
    path.write_bytes(b"old\n")
    calls = []

    def locked(*args):
        raise PermissionError("synthetic locked")

    monkeypatch.setattr(native.os, "replace", locked)
    monkeypatch.setattr(native.time, "monotonic", lambda: 0.0)
    sink = native._LogSink(str(path), max_bytes=4, backups=2)

    def reentrant(*args, **kwargs):
        calls.append(1)
        assert len(calls) <= 1, "diagnostic recursively reentered its failed sink"
        sink.write(b"diag\n")
        raise OSError("synthetic diagnostic handler failure")

    monkeypatch.setattr(native.log, "warning", reentrant)
    for _ in range(20):
        sink.write(b"new\n")
    sink.close()
    assert calls == [1]
    assert path.read_bytes() == b"old\n"
    assert getattr(sink, "discarded_lines", 0) >= 20
