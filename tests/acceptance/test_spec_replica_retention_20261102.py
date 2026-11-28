"""M2: source lifetime applies to recovery replicas, not consumer checkpoints."""
import json

import pytest

from qtrade_agent.maintenance import BackupConfig, FakeDisk, MaintenanceService, RetentionConfig
from qtrade_agent.models import Message, Session
from test_wechat_capture_contract_20261027 import GROUP, NOW, UID, producer_fixture, ready


DAY = 86400
BODY = "synthetic-expired-private-text-20261102"


def ingest(store, clock, *, age=0, ext="source-one", text=BODY):
    msg = Message(account_id="wx94", channel="wechat", session=Session("wx94", GROUP, "group"),
                  dir="out", type="image", text=text, ts_ms=int((clock[0] - age * DAY) * 1000),
                  source="chatlog", ext_msg_id=GROUP + ":" + ext, self=True, state="DELIVERED")
    store.ingest(msg, now_ms=int(clock[0] * 1000))
    return msg


def cleanup(store, clock, root, *, days=30):
    service = MaintenanceService(store, cfg=RetentionConfig(messages_days=days), data_dir=str(root),
                                 disk=FakeDisk(free=100000), clock=lambda: int(clock[0] * 1000),
                                 backup=BackupConfig(backup_dir=str(root / "backup")))
    return service.cleanup_once(now_ms=int(clock[0] * 1000), retention_days=days)


def source_bytes(store):
    return "\n".join(row[0] for row in store.con.execute("SELECT payload_json FROM native_capture_source"))


def producer_bytes(producer):
    with producer.db() as db:
        return "\n".join(str(row[0]) for table, field in (
            ("capture_message", "event"), ("capture_outbox", "payload"), ("capture_rejected", "snapshot"))
            for row in db.execute(f"SELECT {field} FROM {table}"))


@pytest.mark.parametrize("days,age", [(30, 40), (14, 20), (7, 8)])
def test_expired_unconsumed_source_body_is_cleaned_using_source_time(tmp_path, days, age):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        msg = ingest(store, clock, age=age)
        assert BODY in source_bytes(store)
        cleanup(store, clock, tmp_path, days=days)
        assert store.get_message(msg.id) is None
        assert BODY not in source_bytes(store), "recovery replica outlived the source's effective retention"
    finally:
        store.close()


def test_consumed_but_unexpired_source_remains_available_for_recovery(tmp_path):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        ready(producer, adapter, grant, clock)
        ingest(store, clock, age=1)
        producer.tick()
        before = source_bytes(store)
        cleanup(store, clock, tmp_path)
        assert source_bytes(store) == before and BODY in before
    finally:
        store.close()


def test_local_message_absence_is_not_source_expiration(tmp_path):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        msg = ingest(store, clock, age=1)
        before = source_bytes(store)
        with store._tx() as db:
            db.execute("DELETE FROM messages WHERE id=?", (msg.id,))
        cleanup(store, clock, tmp_path)
        assert source_bytes(store) == before and BODY in before
    finally:
        store.close()


def test_cleanup_keeps_source_highwater_and_new_sequence_monotonic(tmp_path):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        ingest(store, clock, age=40)
        maximum = store.capture_source_bounds()[1]
        cleanup(store, clock, tmp_path)
        assert store.capture_source_bounds()[1] == maximum
        ingest(store, clock, ext="fresh", text="valid")
        assert store.capture_source_bounds()[1] > maximum
        assert BODY not in source_bytes(store)
    finally:
        store.close()


@pytest.mark.parametrize("online,authorized", [(True, True), (False, True), (True, False)])
def test_staged_replicas_expire_even_when_offline_or_grant_disabled(tmp_path, online, authorized):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        ready(producer, adapter, grant, clock)
        ingest(store, clock)
        producer.tick()
        assert BODY in producer_bytes(producer)
        adapter.published.clear()
        clock[0] += 31 * DAY
        producer.online_guard = lambda: online
        producer.authorized_guard = lambda: authorized
        cleanup(store, clock, tmp_path)
        producer.tick()
        assert BODY not in producer_bytes(producer)
        assert not any(p["op"] in ("capture_fact", "capture_media", "capture_media_chunk") for p, _ in adapter.published)
    finally:
        store.close()


def test_old_source_cannot_create_new_capture_fact_after_consumer_handshake(tmp_path):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        ready(producer, adapter, grant, clock)
        ingest(store, clock, age=40)
        adapter.published.clear()
        producer.tick()
        assert not any(p["op"] in ("capture_fact", "capture_media") for p, _ in adapter.published)
        assert BODY not in producer_bytes(producer)
    finally:
        store.close()


def test_expired_rejected_snapshot_cannot_restore_body_on_restart(tmp_path):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        ready(producer, adapter, grant, clock)
        ingest(store, clock)
        store.set_account_state("wx94", "stopped")
        store.ensure_account("wx95", "wechat", state="running", self_uid=UID)
        producer.tick()
        assert BODY in producer_bytes(producer)
        clock[0] += 31 * DAY
        cleanup(store, clock, tmp_path)
        producer.tick()
        assert BODY not in producer_bytes(producer)
        store.set_account_state("wx95", "stopped")
        store.set_account_state("wx94", "running")
        producer = type(producer)(store=store, grant=grant, adapter=adapter, root=tmp_path,
                                  clock=lambda: clock[0], online_guard=lambda: True)
        adapter.published.clear()
        ready(producer, adapter, grant, clock)
        producer.tick()
        assert BODY not in source_bytes(store)
        assert not any(p["op"] in ("capture_fact", "capture_media") for p, _ in adapter.published)
    finally:
        store.close()


def test_unexpired_neighbor_replica_and_identity_proofs_are_preserved(tmp_path):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        old = ingest(store, clock, age=40)
        fresh = ingest(store, clock, ext="fresh", text="retained-neighbor")
        before = dict(store.native_identity("wx94"))
        old_source = dict(store.con.execute("SELECT * FROM native_capture_source WHERE message_id=?", (old.id,)).fetchone())
        fresh_source = dict(store.con.execute("SELECT * FROM native_capture_source WHERE message_id=?", (fresh.id,)).fetchone())
        cleanup(store, clock, tmp_path)
        assert dict(store.native_identity("wx94")) == before
        assert dict(store.con.execute("SELECT * FROM native_capture_source WHERE message_id=?", (fresh.id,)).fetchone()) == fresh_source
        proof = store.con.execute("SELECT * FROM native_capture_source WHERE seq=?", (old_source["seq"],)).fetchone()
        assert proof is not None
        for name in ("seq", "account_id", "native_uid", "identity_epoch", "ext_msg_id", "fingerprint"):
            assert proof[name] == old_source[name]
        assert BODY not in proof["payload_json"]
    finally:
        store.close()
