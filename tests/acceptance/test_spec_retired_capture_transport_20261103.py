"""Expired capture facts must not survive in a separate transport journal."""
import gc
import json
import sqlite3
import weakref

import pytest

from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from qtrade_agent.ossbox.capture import WechatCaptureCoordinator
from qtrade_agent.store import Store
from relay.protocol import envelope
from relay.wechat_capture import make_payload
from test_wechat_capture_contract_20261027 import GROUP
from test_spec_capture_volume_boundaries_20261102 import local, populate, DAY


@pytest.mark.parametrize("driver", ["coordinator", "daily-maintenance"])
def test_revoked_capture_grant_does_not_abandon_transmitted_fact_bytes(local, driver):
    # The real InstitutionCollectorHost owns this existing configuration field.
    local.host.data_dir = local.tmp
    local.coordinator = WechatCaptureCoordinator(local.host, grant_path=str(local.grant_path))
    producer = populate(local)
    ready = make_payload(local.grant, "capture_ready", nonce=producer.nonce,
                         lease_until=local.clock[0] + 60, active_native_ids=[GROUP])
    producer.accept_manifest(envelope(producer.adapter.binding, "manifest", ready,
        message_id="synthetic-retention-ready", created_at=local.clock[0],
        expires_at=local.clock[0] + 60))
    local.coordinator.tick()
    assert local.coordinator.error is None
    path = producer.adapter.store.path
    with sqlite3.connect(path) as db:
        ids = [row[0] for row in db.execute("SELECT id,blob FROM ip_delivery")
               if producer.adapter.codec.unpack(row[1])["payload"]["op"] == "capture_fact"]
        assert ids, "fixture must publish actual authenticated capture facts"
        placeholders = ",".join("?" for _ in ids)
        controls = list(db.execute(
            f"SELECT id,kind,fingerprint,first_at,last_at,attempts,acked FROM ip_delivery WHERE id IN ({placeholders})", ids))
    local.grant_path.write_text(json.dumps({"schema_version": 1, "grants": []}))
    local.clock[0] += 31 * DAY
    uploads = list(local.queues.uploads)
    if driver == "coordinator":
        local.coordinator.tick()
    else:
        producer_ref, coordinator_ref = weakref.ref(producer), weakref.ref(local.coordinator)
        local.coordinator = local.host = producer = None
        gc.collect()
        assert producer_ref() is None and coordinator_ref() is None
        local.store.close()
        local.store = Store(str(local.store_path),
            clock=lambda: int(local.clock[0] * 1000)).open()
        MaintenanceService(local.store, cfg=RetentionConfig(), data_dir=str(local.tmp),
            disk=FakeDisk(free=100000), clock=lambda: int(local.clock[0] * 1000)).cleanup_once()
    assert local.queues.uploads == uploads, "retired cleanup must stay local"
    with sqlite3.connect(path) as db:
        assert list(db.execute(
            f"SELECT id,kind,fingerprint,first_at,last_at,attempts,acked FROM ip_delivery WHERE id IN ({placeholders})", ids)) == controls
        assert not any(row[0] for row in db.execute(
            f"SELECT blob FROM ip_delivery WHERE id IN ({placeholders})", ids)), \
            "expired capture fact remains decryptable in its retired transport journal"
