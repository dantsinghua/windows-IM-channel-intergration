"""Candidate04 durable volume boundary gates; real Coordinator.tick only.

OS metadata and a temporary SQLite failure trigger are the injected boundaries.
No real remount/reboot, private grant, network, or retained-owner helper call.
"""
import errno
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from _capture_test_host import open_capture_coordinator
from qtrade_agent.store import Store
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import InstitutionKeys
from test_wechat_capture_contract_20261027 import NOW, UID, Queues, grant
from tests.acceptance.test_spec_replica_retention_20261102 import BODY, DAY, ingest, cleanup


@pytest.fixture
def local(tmp_path):
    clock = [NOW]
    store_path = tmp_path / "agent.sqlite3"
    store = Store(str(store_path), clock=lambda: int(clock[0] * 1000)).open()
    store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
    keys = InstitutionKeys.from_auth(GatewayAuth("synthetic-volume-boundary", b"0123456789abcdef"))
    g, queues = grant(owner_user_id=keys.owner_id), Queues()
    grant_path = tmp_path / "grant.json"
    grant_path.write_text(json.dumps({"schema_version": 1, "grants": [g.as_dict()]}))
    grant_path.chmod(0o600)
    host = SimpleNamespace(root=tmp_path / "owned", keys=keys, workbench=g.workbench_id,
        store=store, client=queues.client, clock=lambda: clock[0], media_provider=None,
        online=lambda *args: True)
    host.rows = lambda: state.store.list_accounts(channel="wechat")
    state = SimpleNamespace(clock=clock, store=store, store_path=store_path, host=host,
        grant=g, grant_path=grant_path, queues=queues, tmp=tmp_path,
        key="capture.retained_owner." + g.grant_id,
        root=host.root / "wechat-capture" / g.grant_id)
    state.db_path = state.root / "capture.sqlite3"
    state.coordinator = open_capture_coordinator(host, grant_path=str(grant_path))
    del host  # The fixture must let daily-maintenance discard the live owner.
    yield state
    state.store.close()


def owners(local):
    return local.store.settings_get(local.key)


def registry_row(local):
    row = local.store.con.execute("SELECT * FROM settings WHERE key=?", (local.key,)).fetchone()
    return tuple(row) if row else None


def capture_rows(local):
    with sqlite3.connect(local.db_path) as db:
        return {table: list(db.execute(f"SELECT * FROM {table} ORDER BY rowid")) for table in (
            "capture_meta", "capture_message", "capture_outbox", "capture_backfill", "capture_rejected")}


def capture_body(local):
    with sqlite3.connect(local.db_path) as db:
        return "\n".join(str(r[0]) for table, field in (
            ("capture_message", "event"), ("capture_outbox", "payload"), ("capture_rejected", "snapshot"))
            for r in db.execute(f"SELECT {field} FROM {table}"))


def populate(local):
    local.coordinator.tick()
    assert local.coordinator.error is None
    ingest(local.store, local.clock)
    local.coordinator.tick()
    assert local.coordinator.error is None
    assert BODY in capture_body(local), "fixture must stage via real Coordinator.tick/_scan"
    return local.coordinator.producers[local.grant.grant_id]


def reconstruct(local, *, reopen=False):
    if reopen:
        local.store.close()
        local.store = Store(str(local.store_path), clock=lambda: int(local.clock[0] * 1000)).open()
        local.host.store = local.store
    local.coordinator = open_capture_coordinator(local.host, grant_path=str(local.grant_path))


def retire(local):
    local.grant_path.write_text(json.dumps({"schema_version": 1, "grants": []}))
    local.clock[0] += 31 * DAY
    cleanup(local.store, local.clock, local.tmp)


def install_v1_record(local, *, mismatch=False):
    """Seed the historical persisted representation, never call migration helpers."""
    old = owners(local)
    assert old["version"] == 2
    value = {**old, "version": 1,
             "root_identity": [local.root.stat().st_dev, local.root.stat().st_ino],
             "db_identity": [local.db_path.stat().st_dev, local.db_path.stat().st_ino]}
    if mismatch:
        value["db_identity"][0] += 4096
    local.store.settings_set(local.key, value, actor="synthetic-v1-fixture")
    return value


def fsid_boundary(local, monkeypatch, mode):
    current = [mode]
    real = os.statvfs
    def observe(path):
        value = real(path)
        if isinstance(path, int) or not Path(os.path.abspath(path)).is_relative_to(local.host.root):
            return value
        if current[0] == "normal":
            return value
        if current[0] == "enosys":
            raise OSError(errno.ENOSYS, "synthetic-statvfs-unavailable")
        fields = {name: getattr(value, name) for name in dir(value) if name.startswith("f_")}
        if current[0] == "zero":
            fields["f_fsid"] = 0
        elif current[0] == "missing":
            fields.pop("f_fsid", None)
        else:
            raise AssertionError("unknown fixture mode")
        return SimpleNamespace(**fields)
    monkeypatch.setattr(os, "statvfs", observe)
    return current


def test_v1_matching_evidence_upgrades_on_tick_and_preserves_native_facts(local):
    populate(local)
    legacy = install_v1_record(local)
    before = capture_rows(local)
    source = [tuple(r) for r in local.store.con.execute("SELECT * FROM native_capture_source")]
    reconstruct(local, reopen=True)
    local.coordinator.tick()
    assert local.coordinator.error is None
    upgraded = owners(local)
    assert upgraded["version"] == 2
    for field in legacy.keys() - {"version", "root_identity", "db_identity"}:
        assert upgraded[field] == legacy[field]
    assert upgraded["root_identity"] == {"fsid": os.statvfs(local.root).f_fsid, "inode": local.root.stat().st_ino}
    assert upgraded["db_identity"] == {"fsid": os.statvfs(local.db_path).f_fsid, "inode": local.db_path.stat().st_ino}
    assert capture_rows(local) == before
    assert [tuple(r) for r in local.store.con.execute("SELECT * FROM native_capture_source")] == source


def test_v1_mismatched_old_device_evidence_is_not_rebound_by_current_grant(local):
    populate(local)
    install_v1_record(local, mismatch=True)
    before, registry = capture_rows(local), registry_row(local)
    uploads = list(local.queues.uploads)
    reconstruct(local)
    local.coordinator.tick()
    assert local.coordinator.error == "CAPTURE_RETAINED_FILE_CHANGED"
    assert local.coordinator.producers == {}
    assert registry_row(local) == registry and capture_rows(local) == before
    assert local.queues.uploads == uploads


def test_v1_upgrade_sql_failure_rolls_back_registry_and_does_not_clean_body(local):
    populate(local)
    install_v1_record(local)
    retire(local)
    registry, before = registry_row(local), capture_rows(local)
    local.store.con.execute("CREATE TRIGGER reject_owner_upgrade AFTER UPDATE OF value_json ON settings "
        "WHEN OLD.key LIKE 'capture.retained_owner.%' BEGIN SELECT RAISE(ABORT,'synthetic-upgrade-failure'); END")
    reconstruct(local)
    local.coordinator.tick()
    assert local.coordinator.retained_cleanup_error == "IntegrityError"
    assert registry_row(local) == registry and capture_rows(local) == before
    assert BODY in capture_body(local)
    local.store.con.execute("DROP TRIGGER reject_owner_upgrade")
    local.coordinator.tick()
    assert local.coordinator.retained_cleanup_error is None
    assert owners(local)["version"] == 2 and BODY not in capture_body(local)


@pytest.mark.parametrize("mode", ["zero", "missing", "enosys"])
def test_missing_fsid_keeps_authorized_business_without_persisting_weak_owner(local, monkeypatch, mode):
    fsid_boundary(local, monkeypatch, mode)
    producer = populate(local)
    assert owners(local) is None
    assert producer.retention_cleanup_enabled is False
    assert local.coordinator.retained_cleanup_error == "CAPTURE_RETAINED_FSID_UNAVAILABLE"
    assert local.queues.uploads, "authorized original hello path must continue"
    # Even while the grant is still live, unknown volume identity is not a
    # license for producer cleanup. Business was demonstrated before expiry.
    local.clock[0] += 31 * DAY
    cleanup(local.store, local.clock, local.tmp)
    local.coordinator.tick()
    assert local.coordinator.error is None and BODY in capture_body(local)
    assert owners(local) is None and producer.retention_cleanup_enabled is False
    local.grant_path.write_text(json.dumps({"schema_version": 1, "grants": []}))
    before, uploads = capture_rows(local), list(local.queues.uploads)
    reconstruct(local, reopen=True)
    local.coordinator.tick()
    assert local.coordinator.producers == {} and owners(local) is None
    assert capture_rows(local) == before and local.queues.uploads == uploads


def test_fsid_recovery_registers_existing_live_producer_before_later_retirement(local, monkeypatch):
    mode = fsid_boundary(local, monkeypatch, "zero")
    producer = populate(local)
    assert owners(local) is None
    mode[0] = "normal"
    local.coordinator.tick()
    assert local.coordinator.error is None
    assert local.coordinator.producers[local.grant.grant_id] is producer
    registered = owners(local)
    cleanup_enabled = producer.retention_cleanup_enabled
    recovery_error = local.coordinator.retained_cleanup_error
    retire(local)
    uploads = list(local.queues.uploads)
    reconstruct(local, reopen=True)
    local.coordinator.tick()
    assert local.queues.uploads == uploads
    retained = BODY in capture_body(local)
    print("VOLUME_LIVE_RECOVERY", {"registered": registered is not None,
        "cleanup_enabled": cleanup_enabled, "recovery_error": recovery_error,
        "retired_body_remains": retained})
    assert not retained, "FSID recovered in live producer but later retirement still abandoned its body"
    assert registered is not None and registered["version"] == 2, "FSID recovered but existing producer never registered durable ownership"
    assert cleanup_enabled is True and recovery_error is None


def test_fsid_recovery_after_reconstruction_registers_legacy_root_and_cleans_retired(local, monkeypatch):
    mode = fsid_boundary(local, monkeypatch, "missing")
    populate(local)
    assert owners(local) is None
    mode[0] = "normal"
    reconstruct(local, reopen=True)
    local.coordinator.tick()
    assert local.coordinator.error is None and owners(local)["version"] == 2
    retire(local)
    uploads = list(local.queues.uploads)
    reconstruct(local, reopen=True)
    local.coordinator.tick()
    assert local.coordinator.retained_cleanup_error is None
    assert BODY not in capture_body(local) and local.queues.uploads == uploads


def test_registered_owner_fsid_outage_recovers_without_rebinding_original_evidence(local, monkeypatch):
    populate(local)
    registry = registry_row(local)
    mode = fsid_boundary(local, monkeypatch, "enosys")
    local.coordinator.tick()
    producer = local.coordinator.producers[local.grant.grant_id]
    assert local.coordinator.error is None and producer.retention_cleanup_enabled is False
    assert registry_row(local) == registry
    mode[0] = "normal"
    local.coordinator.tick()
    recovery_error = local.coordinator.retained_cleanup_error
    assert local.coordinator.error is None
    assert producer.retention_cleanup_enabled is True and registry_row(local) == registry
    retire(local)
    reconstruct(local, reopen=True)
    local.coordinator.tick()
    assert BODY not in capture_body(local)
    print("VOLUME_REGISTERED_RECOVERY", {"cleanup_enabled": producer.retention_cleanup_enabled,
        "recovery_tick_error": recovery_error, "retired_cleanup_error": local.coordinator.retained_cleanup_error})
    assert recovery_error is None, "FSID and cleanup recovered but the recovery tick still reports FSID unavailable"


@pytest.mark.parametrize("damage", ["hardlink", "wide-permission", "wrong-meta-owner"])
def test_retired_tick_refuses_broken_path_permission_or_owner_without_changing_facts(local, damage):
    populate(local)
    retire(local)
    if damage == "hardlink":
        os.link(local.db_path, local.tmp / "unexpected-hardlink.sqlite3")
    elif damage == "wide-permission":
        local.db_path.chmod(0o644)
    else:
        with sqlite3.connect(local.db_path) as db:
            db.execute("UPDATE capture_meta SET value='synthetic-foreign-grant' WHERE key='grant'")
    before, registry = capture_rows(local), registry_row(local)
    raw = local.db_path.read_bytes()
    mode = local.db_path.stat().st_mode
    uploads = list(local.queues.uploads)
    reconstruct(local, reopen=True)
    local.coordinator.tick()
    after = capture_rows(local)
    print("VOLUME_DAMAGED_OWNER", {"damage": damage,
        "error": local.coordinator.retained_cleanup_error, "rows_changed": after != before,
        "body_remains": BODY in capture_body(local)})
    assert registry_row(local) == registry
    assert after == before, "retired cleanup changed facts after path/permission/owner evidence became unsafe"
    assert local.db_path.read_bytes() == raw and local.db_path.stat().st_mode == mode
    assert local.queues.uploads == uploads
    assert local.coordinator.retained_cleanup_error is not None, "unsafe retained root was reported as cleanable"
