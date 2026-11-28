"""Keep the existing explicit cleanup_once retention_days entry point effective."""
from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from test_wechat_capture_contract_20261027 import producer_fixture
from test_spec_replica_retention_20261102 import ingest, source_bytes, BODY, DAY


def test_explicit_cleanup_cap_still_reaches_messages_and_native_source(tmp_path):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        message = ingest(store, clock, age=10)
        before = [tuple(row) for row in store.con.execute(
            "SELECT seq,message_id,account_id,native_uid,identity_epoch,fingerprint,created_ms "
            "FROM native_capture_source")]
        service = MaintenanceService(store, cfg=RetentionConfig(messages_days=30),
            data_dir=str(tmp_path), disk=FakeDisk(free=100000),
            clock=lambda: int(clock[0] * 1000))
        service.cleanup_once(retention_days=7)
        assert store.get_message(message.id) is None, \
            "explicit one-call cleanup bound was ignored by the new scoped lifetime path"
        assert BODY not in source_bytes(store)
        assert [tuple(row) for row in store.con.execute(
            "SELECT seq,message_id,account_id,native_uid,identity_epoch,fingerprint,created_ms "
            "FROM native_capture_source")] == before
        later = ingest(store, clock, age=10, ext="after-one-call-cleanup")
        service.cleanup_once()
        assert store.get_message(later.id) is not None, \
            "a one-call bound silently replaced the ordinary configured default"
        assert store.capture_source_expired(before[0][0], now_ms=int(clock[0] * 1000)) is True
    finally:
        store.close()


def test_ordinary_message_default_does_not_shorten_other_data_class(tmp_path):
    producer, store, adapter, grant, clock = producer_fixture(tmp_path)
    try:
        message = ingest(store, clock, age=10)
        store.insert_audit(kind="system", transport="local", actor="synthetic-test",
            action="synthetic-ordinary-audit", detail={},
            now_ms=int((clock[0] - 10 * DAY) * 1000))
        service = MaintenanceService(store,
            cfg=RetentionConfig(messages_days=7, audit_days=30), data_dir=str(tmp_path),
            disk=FakeDisk(free=100000), clock=lambda: int(clock[0] * 1000))
        service.cleanup_once()
        assert store.get_message(message.id) is None
        assert store.con.execute(
            "SELECT count(*) FROM audit_log WHERE action='synthetic-ordinary-audit'").fetchone()[0] == 1, \
            "ordinary message default was incorrectly applied as an emergency cap to audit retention"
    finally:
        store.close()
