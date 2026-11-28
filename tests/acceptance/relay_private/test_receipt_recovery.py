import sqlite3

import pytest
from relay.protocol import Codec, ProtocolError, session_reset_hash

from .lab import Crash, Lab, NOW, OTHER, PEER


@pytest.fixture
async def lab(tmp_path):
    instance = Lab(tmp_path)
    try:
        yield instance
    finally:
        await instance.close()


@pytest.mark.parametrize("boundary", ["before-device", "after-device"])
async def test_claim_survives_process_death_and_replay(lab, boundary):
    command = lab.command("claim-1")

    def die(cmd):
        if boundary == "after-device":
            lab.counts[cmd["command_id"]] += 1
        raise Crash

    with pytest.raises(Crash):
        lab.ledger.execute(command, die)
    await lab.reopen()
    for _ in range(10):
        state = lab.ledger.execute(command, lambda _: pytest.fail("second native dispatch"))
        assert state["status"] == "unknown"
        assert lab.ledger.reconcile(command, lambda _: {})["status"] == "unknown"
    assert lab.counts["claim-1"] == int(boundary == "after-device")
    if boundary == "after-device":
        native = {"status": "sent", "evidence": "transaction-1", "native_id": "qd:47",
                  "executed_at": NOW + 1}
        lab.clock.now += 86_500
        lab.ledger.reconcile(command, lambda _: native)
        await lab.reopen()
        recovered = lab.ledger.reconcile(command, lambda _: pytest.fail("already terminal"))
        assert (recovered["status"], recovered["native_id"], recovered.get("executed_at")) == (
            "sent", "qd:47", NOW + 1)
        assert lab.ledger.command_for_native("qd:47", PEER) == "claim-1"
        assert lab.ledger.command_for_native("qd:47", OTHER) is None


@pytest.mark.parametrize("state", ["same-batch", "previous-batch", "restart-expired"])
async def test_obsolete_control_cannot_starve_current_send(lab, state):
    lab.ledger.activate_context("current", 11)
    # Authenticated a prior download while still valid. The saved source
    # must continue across a bounded poll and a reopened collector.
    if state == "restart-expired":
        lab.manifest("obsolete", 10, lifetime=40)
        lab.tx.receive_only()
        # Stage a verified envelope before the downtime without consuming it.
        lab.tx.manifest_handler = lambda _: (_ for _ in ()).throw(sqlite3.OperationalError("busy"))
        with pytest.raises(sqlite3.OperationalError):
            lab.tx.poll(control_intake=True)
        lab.clock.now += 100
        await lab.reopen()
    else:
        lab.manifest("obsolete", 10)
        if state == "previous-batch":
            lab.bridge.run_once(limit=1)
    command = lab.command("valid", context_id="current")
    lab.enqueue("command", command)
    lab.bridge.native_send = lab.confirmed
    for _ in range(3):
        lab.bridge.run_once(limit=2)
    assert lab.counts == {"valid": 1}
    assert [(body["status"], body["native_id"]) for _, body in lab.receipts("valid")] == [("sent", "qd:valid")]
    assert not lab.tx.store.pending(lab.tx.stream)


@pytest.mark.parametrize("fault", ["same-version-conflict", "db-locked"])
async def test_unproven_control_keeps_context_and_exposes_fault(lab, fault):
    lab.ledger.activate_context("current", 11)
    lab.manifest("other", 11 if fault == "same-version-conflict" else 12)
    if fault == "db-locked":
        lab.tx.manifest_handler = lambda _: (_ for _ in ()).throw(sqlite3.OperationalError("busy"))
    outcome = lab.bridge.run_once()
    assert outcome["errors"] or lab.tx.delivery_diagnostics()["download_issues"]
    assert lab.counts == {}
    if fault == "db-locked":
        assert lab.tx.store.pending(lab.tx.stream)
    cmd = lab.command("probe", context_id="current")
    assert lab.ledger.execute(cmd, lab.confirmed)["status"] == "sent"


@pytest.mark.parametrize("kind", ["cancel", "session_reset"])
async def test_current_cancellation_or_reset_precedes_native(lab, kind):
    cmd = lab.command("stopped")
    lab.enqueue("command", cmd)
    if kind == "cancel":
        lab.enqueue(kind, cmd)
    else:
        body = {k: cmd[k] for k in ("account_uid", "workbench_id", "owner_user_id", "transport")}
        body.update(reset_id="reset-1", binding_version=1, expected_account_epoch=0, account_epoch=1, phase="request")
        body["request_hash"] = session_reset_hash(body)
        lab.enqueue(kind, body)
    lab.bridge.native_send = lab.confirmed
    lab.bridge.run_once()
    assert not lab.counts
    assert {body["status"] for _, body in lab.receipts("stopped")} == {"cancelled"}


@pytest.mark.parametrize("edge", ["result", "queued", "source-marked", "acked"])
async def test_trusted_expired_source_settles_at_every_durable_boundary(lab, monkeypatch, edge):
    first, second = lab.command("first"), lab.command("second", lifetime=40)
    lab.enqueue("command", first)
    lab.enqueue("command", second)

    def slow(cmd):
        outcome = lab.confirmed(cmd)
        if cmd["command_id"] == "first":
            lab.clock.now += 45
        return outcome

    lab.bridge.native_send = slow
    # Establish source tokens while the two signed commands are in lifetime.
    pending = lab.tx.poll(control_intake=True)
    second_token = next(row["source_token"] for row in pending if row["envelope"]["command_id"] == "second")
    stopped = []

    def cut(fn, matches, *, before=False):
        def operation(*args, **kwargs):
            hit = matches(args)
            if hit and before:
                stopped.append(edge)
                raise Crash
            value = fn(*args, **kwargs)
            if hit:
                stopped.append(edge)
                raise Crash
            return value
        return operation

    with monkeypatch.context() as m:
        if edge in {"result", "queued"}:
            m.setattr(lab.tx, "queue_receipt", cut(lab.tx.queue_receipt,
                      lambda a: a[0]["command_id"] == "second", before=edge == "result"))
        elif edge == "source-marked":
            m.setattr(lab.ledger, "mark_source", cut(lab.ledger.mark_source,
                      lambda a: a[0] == "file-gateway:" + second_token))
        else:
            m.setattr(lab.tx, "ack", cut(lab.tx.ack, lambda a: a[0] == second_token))
        with pytest.raises(Crash):
            lab.bridge.run_once()
    assert stopped == [edge]
    await lab.reopen()
    lab.bridge.native_send = slow
    for _ in range(4):
        await lab.host.run_once()
    assert lab.counts == {"first": 1}
    rows = lab.receipts("second")
    assert len(rows) == 1
    assert rows[0][1]["status"] == "failed"
    assert "expir" in rows[0][1]["evidence"].lower()
    assert not lab.tx.store.pending(lab.tx.stream)


@pytest.mark.parametrize("fault", [ProtocolError, sqlite3.OperationalError])
async def test_receipt_persistence_failure_retains_source_and_never_resends(lab, monkeypatch, fault):
    command = lab.command("outage")
    lab.enqueue("command", command)
    lab.bridge.native_send = lab.confirmed

    def unavailable(*args, **kwargs):
        raise fault("synthetic persistence conflict")

    with monkeypatch.context() as m:
        m.setattr(lab.tx, "queue_receipt", unavailable)
        assert lab.bridge.run_once()["errors"]
    assert lab.counts == {"outage": 1}
    assert len(lab.tx.store.pending(lab.tx.stream)) == 1
    assert not lab.receipts("outage")
    await lab.reopen()
    lab.bridge.native_send = lab.confirmed
    lab.bridge.run_once()
    assert lab.counts == {"outage": 1}
    assert lab.receipts("outage")[0][1]["status"] == "sent"


async def test_requeue_of_uploaded_receipt_is_insert_only(lab):
    command = lab.command("repeat")
    outcome = lab.ledger.execute(command, lab.confirmed)
    identity = lab.tx.publish_receipt(command, outcome)
    await lab.reopen()
    lab.clock.now += 3
    assert lab.tx.queue_receipt(command, outcome) == identity
    assert lab.tx.flush_publications() == 0
    assert [item[0] for item in lab.receipts("repeat")] == [identity]


async def test_first_download_expired_or_unverifiable_is_quarantined(lab):
    lab.enqueue("command", lab.command("expired", lifetime=10))
    lab.clock.now += 11
    lab.tx.inbound.upload("invalid.bin", b"synthetic unauthenticated input")
    lab.bridge.native_send = lab.confirmed
    lab.bridge.run_once()
    assert lab.counts == {}
    assert not lab.receipts("expired")
    issues = lab.tx.delivery_diagnostics()["download_issues"]
    assert sum(item["state"] == "QUARANTINED" for item in issues) == 2


@pytest.mark.parametrize("settled", ["sent", "unknown", "cancelled"])
async def test_expiry_respects_existing_claim_and_durable_decision(lab, settled):
    cmd = lab.command("existing", lifetime=40)
    lab.enqueue("command", cmd)
    assert len(lab.tx.poll(control_intake=True)) == 1
    if settled == "cancelled":
        state = lab.ledger.cancel(cmd)
    elif settled == "sent":
        state = lab.ledger.execute(cmd, lab.confirmed)
    else:
        def lost(prior):
            lab.counts[prior["command_id"]] += 1
            return {"status": "unknown", "evidence": "synthetic reply lost"}
        state = lab.ledger.execute(cmd, lost)
    assert state["status"] == settled
    lab.clock.now += 45
    await lab.reopen()
    lab.bridge.native_send = lambda _: pytest.fail("expired durable claim retried at device")
    await lab.host.run_once()
    results = lab.receipts("existing")
    assert results and all(out["status"] == settled for _, out in results)
    assert lab.counts.get("existing", 0) == int(settled != "cancelled")


async def test_late_native_ack_uses_original_time_through_wire_and_old_reader(lab):
    command = lab.command("cross-midnight")
    occurred = float(NOW - 40)
    first = lab.ledger.execute(command, lambda _: {"status": "unknown", "evidence": "lost-reply"})
    lab.tx.publish_receipt(command, first)
    lab.clock.now += 86_400
    confirmed = lab.ledger.reconcile(command, lambda _: {
        "status": "sent", "evidence": "unique-action", "native_id": "qd:124", "executed_at": occurred})
    lab.tx.publish_receipt(command, confirmed)
    # Existing wire codec accepts the correction. Read in reverse delivery order.
    reader = Codec(lab.binding, clock=lab.clock)
    wire = [reader.unpack(f.content)["payload"] for f in reversed(lab.tx.outbound.uploaded)]
    assert [(item["status"], item.get("executed_at")) for item in wire] == [("sent", occurred), ("unknown", None)]
    assert all(item["command_id"] == command["command_id"] for item in wire)
