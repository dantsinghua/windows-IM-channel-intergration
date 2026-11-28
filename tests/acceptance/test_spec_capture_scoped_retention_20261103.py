"""Producer replicas inherit the scoped source deadline, not an extra global OR."""
import json
import os
from pathlib import Path

import pytest

from qtrade_agent.maintenance import BackupConfig, FakeDisk, MaintenanceService, RetentionConfig
from test_wechat_capture_contract_20261027 import GROUP, producer_fixture, ready
from tests.acceptance.test_spec_replica_retention_20261102 import BODY, ingest, producer_bytes


@pytest.mark.parametrize("global_days,account_days,session_days,retained", [
    (7, 14, 30, True),
    (30, 14, 7, False),
])
def test_staged_capture_body_and_backfill_follow_source_override_after_maintenance(
        tmp_path, global_days, account_days, session_days, retained):
    from qtrade_agent.ossbox import capture
    from qtrade_agent.store import store as store_module
    from qtrade_agent import maintenance as maintenance_module
    sources = {module.__name__: module.__file__ for module in (capture, store_module, maintenance_module)}
    frozen_root = os.environ.get("B6_TEST_SOURCE_ROOT")
    if frozen_root:
        assert all(Path(path).resolve().is_relative_to(Path(frozen_root).resolve()) for path in sources.values())
    print("PRODUCER_SCOPE_IMPORTS", json.dumps(sources, sort_keys=True))
    producer, store, adapter, grant, clock = producer_fixture(tmp_path / "producer")
    try:
        # Stage a ten-day source while the existing ordinary default is 30.
        # No consumer-ready handshake yet: the durable fact remains unpublished.
        msg = ingest(store, clock, age=10, ext="scoped-producer")
        producer.tick()
        assert BODY in producer_bytes(producer)
        with producer.db() as db:
            assert db.execute("SELECT COUNT(*) FROM capture_message").fetchone()[0] == 1
            assert db.execute("SELECT published FROM capture_outbox").fetchone()[0] == 0
            control = tuple(db.execute("SELECT id,source_seq,content_hash,media_hash FROM capture_message").fetchone())
        store.patch_account("wx94", retention_days=account_days)
        with store._tx() as db:
            db.execute("UPDATE sessions SET retention_days=? WHERE id=?", (session_days, "wx94:" + GROUP))
        source = store.con.execute("SELECT seq FROM native_capture_source WHERE message_id=?", (msg.id,)).fetchone()[0]
        evidence = [tuple(r) for r in store.con.execute(
            "SELECT seq,message_id,native_uid,identity_epoch,fingerprint,created_ms FROM native_capture_source")]
        service = MaintenanceService(store, cfg=RetentionConfig(messages_days=global_days),
            data_dir=str(tmp_path), disk=FakeDisk(free=100000), clock=lambda: int(clock[0] * 1000),
            backup=BackupConfig(backup_dir=str(tmp_path / "backup")))
        service.cleanup_once()
        source_expired = store.capture_source_expired(source, now_ms=int(clock[0] * 1000))
        message_present = store.get_message(msg.id) is not None
        # Backfill and the real handshake/tick exercise both _expired guards and
        # replica cleanup. No retention predicate/helper is monkeypatched.
        producer.request_backfill(GROUP, msg.ext_msg_id)
        publication_start = len(adapter.published)
        ready(producer, adapter, grant, clock)
        producer.tick()
        with producer.db() as db:
            assert tuple(db.execute("SELECT id,source_seq,content_hash,media_hash FROM capture_message").fetchone()) == control
            backfill = dict(db.execute("SELECT state,error FROM capture_backfill").fetchone())
            published = db.execute("SELECT published FROM capture_outbox").fetchone()[0]
        assert [tuple(r) for r in store.con.execute(
            "SELECT seq,message_id,native_uid,identity_epoch,fingerprint,created_ms FROM native_capture_source")] == evidence
        facts = [payload for payload, _ in adapter.published[publication_start:] if payload["op"] in ("capture_fact", "capture_media")]
        actual = dict(message_present=message_present, source_expired=source_expired,
            replica_body=BODY in producer_bytes(producer), backfill_staged=backfill["state"] == "staged",
            published=bool(published), emitted_body=any(BODY in json.dumps(p) for p in facts))
        expected = dict(message_present=retained, source_expired=not retained, replica_body=retained,
                        backfill_staged=retained, published=retained, emitted_body=retained)
        print("PRODUCER_SCOPE_RESULT", {"global": global_days, "account": account_days, "session": session_days,
              "actual": actual, "expected": expected, "backfill": backfill})
        assert actual == expected, "producer cleanup/stage/delivery must inherit scoped source lifetime without an extra global cutoff"
    finally:
        store.close()
