"""A failed bounded deadline handoff must remain reachable on later cleanup."""
import sqlite3
import json

from qtrade_agent.events import message_payload
from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from qtrade_agent.models import Message, Session
from qtrade_agent.ossbox import retention
from test_spec_replica_depth_20261102 import local, observe, DAY, BODY


def test_deadline_tightening_retries_middle_batch_after_shared_write_failure(local, monkeypatch):
    for number in range(21):
        observe(local, ext=f"bounded-retention-{number}")
        local.now[0] += 1
    local.host._flush_native()
    path = local.transport.store.path
    with sqlite3.connect(path) as db:
        controls = list(db.execute("SELECT id,fingerprint,acked FROM ip_delivery ORDER BY id"))
        assert len(controls) == 21
        assert db.execute("SELECT count(*) FROM ip_delivery WHERE blob IS NOT NULL").fetchone()[0] == 21
    local.store.patch_account("qd90", retention_days=7)
    local.now[0] += 8 * DAY
    original = retention.scrub_retained_replicas
    calls = []

    def transient_failure(**kwargs):
        if str(kwargs["path"]).endswith("publication.sqlite3"):
            calls.append(dict(kwargs["source_deadlines"]))
            if len(calls) == 2:
                raise sqlite3.OperationalError("synthetic-middle-deadline-handoff-failure")
        return original(**kwargs)

    monkeypatch.setattr(retention, "scrub_retained_replicas", transient_failure)
    maintenance = MaintenanceService(local.store,
        cfg=RetentionConfig(messages_days=30, cleanup_batch=10), data_dir=str(local.root),
        disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000))
    sent = list(local.transport.outbound.sent)
    for _ in range(20):
        maintenance.cleanup_once()
    assert len(calls) >= 3, "fixture must inject once and allow subsequent real cleanup"
    assert local.store.count_messages("qd90") == 0
    assert local.transport.outbound.sent == sent
    with sqlite3.connect(path) as db:
        assert list(db.execute("SELECT id,fingerprint,acked FROM ip_delivery ORDER BY id")) == controls
        remaining = list(db.execute("SELECT id FROM ip_delivery WHERE blob IS NOT NULL"))
        assert not remaining, "retired middle batch lost its shortened deadline after one failed handoff"
        assert not any(BODY in row[0] for row in db.execute("SELECT data FROM tx_event"))


def test_live_early_batch_cannot_starve_later_sources_after_scope_tightens(local):
    for number in range(10):
        observe(local, ext=f"long-lived-front-{number}")
        local.now[0] += 1
    local.store.con.execute("UPDATE sessions SET retention_days=14 WHERE id='qd90:20002'")
    for number in range(11):
        msg = Message(account_id="qd90", channel="qidian", session=Session("qd90", "20003", "private"),
            dir="in", type="text", text=BODY, ts_ms=int(local.now[0] * 1000),
            source="qidian_db", ext_msg_id=f"later-tightened-{number}")
        result = local.store.ingest(msg, now_ms=int(local.now[0] * 1000))
        msg.id = result.id
        local.host.observe(event="message", payload=message_payload(msg, late_after_s=60),
            account_id=msg.account_id, event_id="ws-" + msg.ext_msg_id,
            channel="qidian", source_seq=number + 11)
        local.now[0] += 1
    local.store.con.execute("UPDATE sessions SET retention_days=30 WHERE id='qd90:20003'")
    local.host._flush_native()
    path = local.transport.store.path
    with sqlite3.connect(path) as db:
        expired_ids = [row[0] for row in db.execute("SELECT id,data FROM tx_event")
                       if json.loads(row[1])["session"]["native_id"] == "20003"]
        controls = list(db.execute("SELECT id,fingerprint,acked FROM ip_delivery ORDER BY id"))
    assert len(expired_ids) == 11 and len(controls) == 21
    local.store.con.execute("UPDATE sessions SET retention_days=3 WHERE id='qd90:20003'")
    local.now[0] += 4 * DAY
    maintenance = MaintenanceService(local.store,
        cfg=RetentionConfig(messages_days=30, cleanup_batch=10), data_dir=str(local.root),
        disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000))
    for _ in range(20):
        maintenance.cleanup_once()
    assert local.store.count_messages("qd90") == 10
    with sqlite3.connect(path) as db:
        assert list(db.execute("SELECT id,fingerprint,acked FROM ip_delivery ORDER BY id")) == controls
        expired = set(expired_ids)
        live_count = 0
        for identifier, blob in db.execute("SELECT id,blob FROM ip_delivery"):
            if identifier in expired:
                assert not blob, "always scanning the live front batch stranded a newly expired later source"
            else:
                assert blob, "unexpired neighboring session lost its data"
                live_count += 1
        assert live_count == 10
