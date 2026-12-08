import sqlite3
import json

import pytest
from relay.protocol import ProtocolError
from server.receiver_ledger import ReceiverLedger
from qtrade_agent.bus.bus import canonical_args_hash

from .device import Device
from .lab import BODY, Lab, OTHER, PEER, SLOT


@pytest.fixture
async def pair(tmp_path):
    lab = Lab(tmp_path)
    device = Device(lab)
    device.connect()
    try:
        yield lab, device
    finally:
        await lab.close()


def audit_count(lab, key):
    with sqlite3.connect(lab.ledger.path) as db:
        return db.execute("SELECT count(*) FROM rx_audit WHERE scope=? AND command_id=?",
                          (lab.ledger.scope, key)).fetchone()[0]


async def test_late_proof_repairs_original_while_independent_out_does_not_hold_new_commands(pair):
    lab, device = pair
    device.readback = False
    first = lab.command("late", lifetime=300)
    lab.enqueue("command", first)
    await lab.host.run_once()
    assert lab.receipts("late")[-1][1]["status"] == "unknown"
    assert device.taps == [(PEER, BODY)]
    ack_id = device.native_id
    # First query predates late proof. A separate same-text message belongs
    # to neither the pending command nor the following commands.
    lab.enqueue("query", first)
    await lab.host.run_once()
    lab.bridge.publish_native(dict(event_id="unclassified", peer_id=PEER, direction="out", text=BODY,
                              ext_msg_id="qd:external", occurred_at=device.native_seconds))
    lab.enqueue("command", lab.command("same-peer", lifetime=300))
    lab.enqueue("command", lab.command("different-peer", peer=OTHER, lifetime=300))
    dispatches = []
    def confirmed(cmd):
        dispatches.append(cmd["command_id"])
        return lab.confirmed(cmd)
    lab.bridge.native_send = confirmed
    await lab.host.run_once()
    assert sorted(dispatches) == ["different-peer", "same-peer"]
    assert lab.receipts("same-peer")[-1][1]["status"] == "sent"
    assert lab.ledger.command_for_native("qd:external", PEER) is None
    assert lab.receipts("late")[-1][1]["status"] == "unknown"
    count = audit_count(lab, "late")
    for _ in range(4):
        await lab.host.run_once()
    assert audit_count(lab, "late") == count
    lab.clock.now += 16
    await lab.reopen()
    device.connect()
    lab.bridge.native_send = confirmed
    device.native_row(ext=ack_id)
    for _ in range(12):
        lab.clock.now += 3
        await lab.host.run_once()
    assert device.taps == [(PEER, BODY)]
    assert sorted(dispatches) == ["different-peer", "same-peer"]
    receipts = [v for _, v in lab.receipts("late") if v["status"] == "sent"]
    assert len(receipts) == 1
    assert (receipts[0]["native_id"], receipts[0]["executed_at"]) == (ack_id, device.native_seconds)
    assert lab.ledger.command_for_native(ack_id, PEER) == "late"


async def test_idle_host_recreates_missing_receipt_with_no_downlink_source(pair):
    lab, _ = pair
    # Arm the installation checkpoint before landing a terminal result. Simulate
    # power loss between that durable result and the first receipt enqueue.
    await lab.host.run_once()
    cmd = lab.command("missing-receipt")
    outcome = lab.ledger.execute(cmd, lab.confirmed)
    assert outcome["status"] == "sent"
    assert not lab.receipts("missing-receipt")
    await lab.reopen()
    for _ in range(5):
        lab.clock.now += 5
        await lab.host.run_once()
    assert len(lab.receipts("missing-receipt")) == 1
    assert lab.counts == {"missing-receipt": 1}


@pytest.mark.parametrize("fault", ["different-peer", "different-body", "another-native-id"])
async def test_correlated_action_still_requires_unique_matching_native_row(pair, fault):
    lab, device = pair
    cmd = lab.command("mismatch")
    device.readback = False
    assert (await device.send(cmd))["status"] == "unknown"
    if fault == "different-peer":
        device.native_row(peer=OTHER)
    elif fault == "different-body":
        device.native_row(text=BODY+" ")
    else:
        device.native_row(ext="qd:other")
    assert lab.port.native_reconcile(cmd)["status"] == "unknown"
    assert device.taps == [(PEER, BODY)]


async def test_two_commands_cannot_own_same_native_id(pair):
    lab, device = pair
    first, second = lab.command("owner-1"), lab.command("owner-2")
    assert (await device.send(first))["status"] == "sent"
    lab.enqueue("command", second)
    await lab.host.run_once()
    assert device.taps.count((PEER, BODY)) <= 2
    assert lab.ledger.command_for_native(device.native_id, PEER) == "owner-1"
    assert not any(r["status"] == "sent" for _, r in lab.receipts("owner-2"))
    assert lab.port.native_reconcile(second)["status"] != "sent"


async def test_conflicting_native_ids_for_original_trace_cannot_be_reassigned(pair):
    lab, device = pair
    cmd = lab.command("one-trace")
    device.readback = False
    assert (await device.send(cmd))["status"] == "unknown"
    trace = lab.store.idem_get(SLOT, cmd["command_id"])["trace_id"]
    try:
        lab.store.record_qidian_action(trace, "qd:second-id", device.native_seconds)
    except (ValueError, ProtocolError):
        pass
    device.native_row(ext="qd:second-id")
    assert lab.port.native_reconcile(cmd)["status"] != "sent"
    assert device.taps == [(PEER, BODY)]


async def test_old_ledger_claim_survives_adoption_without_manufactured_time(pair):
    lab, _ = pair
    cmd = lab.command("legacy-unresolved")
    # Exercise the supplied legacy SDK's public writer, then the installed
    # production host's reader. Native ownership is absent on the old side.
    old = ReceiverLedger(lab.ledger.path, lab.binding, clock=lab.clock)
    assert old.execute(cmd, lambda _: {"status": "unknown", "evidence": "legacy-timeout"})["status"] == "unknown"
    await lab.reopen()
    lab.enqueue("command", cmd)
    lab.bridge.native_send = lambda _: pytest.fail("upgraded collector re-executed old claim")
    await lab.host.run_once()
    rows = lab.receipts("legacy-unresolved")
    assert rows and all(r["status"] == "unknown" and not r.get("executed_at") for _, r in rows)
    assert not lab.ledger.command_for_native("qd:missing", PEER)


@pytest.mark.parametrize("old_result", ["weak-success", "timeout-no-start"])
async def test_pre_upgrade_done_row_cannot_prove_a_new_native_fact(pair, old_result):
    lab, device = pair
    cmd = lab.command("legacy-command")
    trace, args, ts = "legacy-trace", {"session": PEER, "text": BODY}, lab.clock.millis()
    lab.store.idem_claim(account_id=SLOT, key=cmd["command_id"], op="send_text", args_hash=canonical_args_hash(args),
                         trace_id=trace, now_ms=ts, ttl_days=7)
    lab.store.insert_command(trace_id=trace, account_id=SLOT, op="send_text", args_json=json.dumps(args),
                             idempotency_key=cmd["command_id"], confirm=True, timeout_ms=30_000,
                             transport="http", actor="xunjia-v2-collector", ip=None, now_ms=ts)
    success = old_result == "weak-success"
    if success:
        lab.store.command_started(trace, ts)
        device.native_row()
    proof = {"ext_msg_id": device.native_id, "confirmed_by": "ingest_merge"} if success else {}
    code = "DELIVERED" if success else "TIMEOUT"
    lab.store.finish_command(trace_id=trace, ok=success, code=code, data=proof, cost_ms=50,
                             source="qidian_db", error_message=None, retryable=False, needs_human=False,
                             confirmed_by=proof.get("confirmed_by"), confirm_ms=None, now_ms=ts+50)
    lab.store.idem_finish(account_id=SLOT, key=cmd["command_id"], status="DONE", result_code=code, now_ms=ts+50)
    await lab.reopen()
    assert lab.port.native_reconcile(cmd)["status"] == "unknown"
    assert device.taps == []
