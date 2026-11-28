import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from qtrade_agent.adapters.qidian.ui import serial_of
from qtrade_agent.models import Command, CommandResult
from qtrade_agent.screen_scrcpy import ScrcpyBackend, ScrcpySession, control_bytes

from .device import Device
from .lab import BODY, Lab, PEER, SLOT


async def until(check):
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(.005)


@asynccontextmanager
async def blocked_queue(lab, device):
    device.connect()
    adapter = lab.bus.adapters["qidian"]
    ready, release = asyncio.Event(), asyncio.Event()
    tasks = []
    async def blocking(acct, cmd):
        ready.set()
        await release.wait()
        return CommandResult(True, "OK", cmd.trace_id)
    adapter.execute = blocking
    def start(key):
        task = asyncio.create_task(lab.bus.submit(Command(SLOT, "get_state", {}, idempotency_key=key)))
        tasks.append(task)
    start("blocking")
    try:
        await asyncio.wait_for(ready.wait(), timeout=4)
        yield start, release
    finally:
        release.set()
        await asyncio.gather(*tasks)


@pytest.mark.parametrize("lifetime,expect_click", [(120, True), (34, False)])
async def test_queue_time_counts_toward_signature_but_not_native_readback(tmp_path, lifetime, expect_click):
    lab = Lab(tmp_path)
    device = Device(lab)
    try:
        async with blocked_queue(lab, device) as (_, release):
            cmd = lab.command("queued", lifetime=lifetime)
            pending = asyncio.create_task(device.send(cmd))
            await until(lambda: lab.store.idem_get(SLOT, "queued"))
            lab.clock.now += 35
            def spend_execution_budget():
                lab.clock.now += 30
                device.native_seconds = int(lab.clock())
            device.after_write = spend_execution_budget
            release.set()
            state = await asyncio.wait_for(pending, timeout=5)
        assert device.taps == ([(PEER, BODY)] if expect_click else [])
        if expect_click:
            assert state["status"] == "sent" and state["native_id"] == device.native_id
        else:
            assert state["status"] in {"cancelled", "failed"}
    finally:
        await lab.close()


async def test_positive_proof_of_full_queue_records_failure_without_dispatch(tmp_path):
    lab = Lab(tmp_path, queue_max=1)
    device = Device(lab)
    try:
        async with blocked_queue(lab, device) as (start, _):
            start("queued-behind")
            await until(lambda: lab.store.idem_get(SLOT, "queued-behind"))
            state = await asyncio.wait_for(device.send(lab.command("full-queue")), timeout=5)
            assert state["status"] == "failed" and "queue" in state["evidence"].lower()
            assert device.taps == [] and device.edit_log == []
    finally:
        await lab.close()


@pytest.mark.parametrize("method", ["ws-key", "ws-ime", "rest-ime"])
async def test_stale_manual_input_cannot_modify_checked_draft_or_run_after_handoff(tmp_path, method):
    lab = Lab(tmp_path)
    device = Device(lab)
    device.wait_commit = asyncio.Event()
    device.connect()
    serial = serial_of(SLOT)
    manual = []

    async def inject(*args, **kwargs):
        manual.append("device")
        device.editor += "manual"
        return 0, b""
    controls = ScrcpyBackend(lambda _: (serial, 12345), adb=SimpleNamespace(run=inject))
    channel = SimpleNamespace(account_id=SLOT, serial=serial, width=320, height=240,
                              meta=lambda: {}, send_control=inject)
    session = ScrcpySession(controls, channel, SimpleNamespace(paused=False))
    signed = asyncio.create_task(device.send(lab.command("editing")))
    sent = None
    try:
        await asyncio.wait_for(device.entered_commit.wait(), timeout=5)
        if method == "rest-ime":
            action = controls.inject(SLOT, {"type": "text", "text": "合成"})
        elif method == "ws-ime":
            action = session.control({"type": "text", "text": "合成"})
        else:
            action = session.control({"type": "key", "keycode": "ENTER", "action": "down"})
        sent = asyncio.create_task(action)
        await asyncio.sleep(.03)
        assert not manual
        device.wait_commit.set()
        out = await asyncio.wait_for(signed, timeout=5)
        await asyncio.gather(sent, return_exceptions=True)
        assert all(body == BODY for _, body in device.taps)
        assert len(device.taps) <= 1
        if out["status"] == "sent":
            assert device.taps == [(PEER, BODY)]
        # A new operator action once ownership has settled must still work.
        manual.clear()
        await controls.inject(SLOT, {"type": "text", "text": "合成"})
        assert manual == ["device"]
    finally:
        device.wait_commit.set()
        await asyncio.gather(signed, *([sent] if sent else []), return_exceptions=True)
        await lab.close()


@pytest.mark.parametrize("takeover", ["new-ws", "rest"])
async def test_takeover_drains_dispatched_write_and_discards_only_old_waiting_frame(takeover):
    ready, release = asyncio.Event(), asyncio.Event()
    history = []
    frames = {key: {"type": "text", "text": key} for key in ("first", "stale", "new", "later")}
    encoded = {tuple(control_bytes(frame, 320, 240)): key for key, frame in frames.items()}
    async def wire(blobs):
        key = encoded[tuple(blobs)]
        history.append("begin-" + key)
        if key == "first":
            ready.set()
            await release.wait()
        history.append("end-" + key)
    async def adb_run(serial, *args, **kwargs):
        history.append("other-device" if serial == serial_of("qd19") else "new-rest")
        return 0, b""
    backend = ScrcpyBackend(lambda aid: (serial_of(aid), 12345), adb=SimpleNamespace(run=adb_run))
    channel = SimpleNamespace(account_id=SLOT, serial=serial_of(SLOT), width=320, height=240,
                              meta=lambda: {}, send_control=wire)
    old = ScrcpySession(backend, channel, SimpleNamespace(paused=False))
    new = ScrcpySession(backend, channel, SimpleNamespace(paused=False))
    tasks = [asyncio.create_task(old.control(frames["first"]))]
    try:
        await asyncio.wait_for(ready.wait(), timeout=3)
        tasks.append(asyncio.create_task(old.control(frames["stale"])))
        await asyncio.sleep(.02)
        new_action = new.control(frames["new"]) if takeover == "new-ws" else backend.inject(SLOT, frames["new"])
        tasks.append(asyncio.create_task(new_action))
        await asyncio.sleep(.02)
        # Watching and writing on a different physical account remains available.
        await asyncio.wait_for(backend.inject("qd19", frames["new"]), timeout=2)
        assert history == ["begin-first", "other-device"]
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=3)
        assert history == (["begin-first", "other-device", "end-first"] +
                           (["begin-new", "end-new"] if takeover == "new-ws" else ["new-rest"]))
        if takeover == "new-ws":
            await new.control(frames["later"])
            assert history[-2:] == ["begin-later", "end-later"]
        else:
            await backend.inject(SLOT, frames["later"])
            assert history[-1] == "new-rest"
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
