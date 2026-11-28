"""Interleavings between the scheduler, two physical identities and device writes."""
import asyncio
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from qtrade_agent.adapters.base import Account
from qtrade_agent.adapters.qidian.ui import serial_of
from qtrade_agent.screen_scrcpy import ScrcpyBackend

from .device import Device
from .lab import BODY, Lab, OTHER, PEER, SLOT, UID


def out_event(lab, ext, event="echo", **extra):
    return dict(event_id=event, peer_id=PEER, direction="out", text=BODY, ext_msg_id=ext,
                occurred_at=int(lab.clock()), **extra)


@pytest.fixture
async def lab(tmp_path):
    instance = Lab(tmp_path)
    try:
        yield instance
    finally:
        await instance.close()


@pytest.mark.parametrize("limit,total", [(1, 2), (50, 55)], ids=["two-internal-polls", "more-than-one-page"])
async def test_held_peer_never_starves_ready_peer_at_a_poll_boundary(lab, limit, total):
    waiting = lab.command("claimed", lifetime=300)
    result = lab.ledger.execute(waiting, lambda _: {"status": "unknown", "evidence": "synthetic-needs-readback"})
    assert result["status"] == "unknown"
    lab.bridge.publish_native(out_event(lab, "qd:unresolved"))
    held = [lab.command(f"held-{n}", lifetime=300) for n in range(total-1)]
    ready = lab.command("ready", peer=OTHER, lifetime=300)
    commands = [ready, *held] if limit == 1 else [*held, ready]
    for cmd in commands:
        lab.enqueue("command", cmd)
    # Authenticated pending precedes the measured scheduler cycle; both calls
    # to _poll_pending within each real gateway poll see the same two sources.
    lab.tx.receive_only(limit=total)
    lab.tx.poll(limit=total, control_intake=True)
    lab.bridge.native_send = lab.confirmed
    for _ in range(8):
        lab.bridge.run_once(limit=limit)
        if lab.counts.get("ready"):
            break
    assert lab.counts == {"ready": 1}
    receipts = lab.receipts("ready")
    assert len(receipts) == 1 and receipts[0][1]["status"] == "sent"
    assert all(not lab.receipts(cmd["command_id"]) for cmd in held)


@pytest.mark.parametrize("role", ["human", "unknown"])
async def test_native_mapping_before_echo_wins_over_weaker_role_hint(lab, role):
    original = lab.command("mapped")
    native = lab.ledger.execute(original, lab.confirmed)["native_id"]
    event = out_event(lab, native, "first-mapped-event", role=role)
    lab.bridge.publish_native(event)
    assert lab.ledger.event_control(event["event_id"]) == {}
    deferred = lab.ledger.frozen_out(event["event_id"])
    assert deferred["source_command_id"] == original["command_id"]
    assert deferred.get("role") != "human"
    follower = lab.command("permitted")
    assert lab.ledger.execute(follower, lab.confirmed)["status"] == "sent"


async def test_native_evidence_from_first_identity_generation_repairs_only_its_original_ledger(lab):
    device = Device(lab)
    device.connect()
    device.readback = False
    cmd = lab.command("old-a", lifetime=300)
    lab.enqueue("command", cmd)
    await lab.host.run_once()
    assert lab.receipts("old-a")[-1][1]["status"] == "unknown"
    original = lab.ledger.path
    device.native_row()
    # Late verified evidence had reached A's generation on disk; simulate identity
    # change before the periodic reconciliation worker had consumed that evidence.
    old = UID
    for epoch, uid in enumerate(("880000088", UID), 1):
        await lab.host.stop()
        marker = lab.store.observe_qidian_identity(SLOT, old, uid, now_ms=lab.clock.millis())
        assert marker["self_uid"] == uid and lab.store.native_identity(SLOT)["epoch"] == epoch
        lab.owner.hosts.clear()
        lab.host = lab.owner._make_host(lab.store.get_account(SLOT))
        lab.owner.hosts[(SLOT, uid)] = lab.host
        lab.host._active = True
        lab.bridge, lab.ledger, lab.port = lab.host.bridge, lab.host.ledger, lab.host.port
        lab.tx = lab.bridge.adapters["oss"]
        old = uid
    assert lab.ledger.path != original and lab.store.native_identity(SLOT)["epoch"] == 2
    for _ in range(12):
        lab.clock.now += 5
        await lab.host.run_once()
    with sqlite3.connect(original) as db:
        old_state = db.execute("SELECT status FROM rx_command WHERE command_id=?", ("old-a",)).fetchone()
    assert old_state == ("sent",)
    assert lab.ledger.command_for_native(device.native_id, PEER) is None
    assert [r["native_id"] for _, r in lab.receipts("old-a") if r["status"] == "sent"] == [device.native_id]
    assert device.taps == [(PEER, BODY)]


async def test_cancelled_ui_task_cannot_release_an_already_dispatched_adb_write(lab):
    device = Device(lab)
    ui = device.connect()
    blocked, release = threading.Event(), threading.Event()
    operations = []
    shell = device.shell
    def physical_write():
        operations.append("physical-start")
        blocked.set()
        if not release.wait(timeout=5):
            raise AssertionError("fixture did not release the isolated thread")
        operations.append("physical-finished")
    async def shell_with_thread(serial, cmd):
        if cmd.startswith("input tap") and not blocked.is_set():
            await asyncio.to_thread(physical_write)
        return await shell(serial, cmd)
    device.shell = shell_with_thread
    async def manual_write(*args, **kwargs):
        operations.append("operator")
        return 0, b""
    stream = ScrcpyBackend(lambda _: (serial_of(SLOT), 12345), adb=SimpleNamespace(run=manual_write))
    task = asyncio.create_task(ui.send(Account(SLOT, "qidian", "running", self_uid=UID), PEER, BODY))
    operator = None
    try:
        assert await asyncio.to_thread(blocked.wait, 3)
        task.cancel()
        operator = asyncio.create_task(stream.inject(SLOT, {"type": "text", "text": "新"}))
        await asyncio.sleep(.04)
        assert operations == ["physical-start"]
        release.set()
        await asyncio.wait_for(asyncio.gather(task, operator, return_exceptions=True), timeout=3)
        assert operations == ["physical-start", "physical-finished", "operator"]
    finally:
        release.set()
        await asyncio.gather(task, *([operator] if operator else []), return_exceptions=True)
