"""M2: retiring a grant must not abandon its verified local data lifetime."""
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from qtrade_agent.ossbox.capture import WechatCaptureProducer
from _capture_test_host import open_capture_coordinator
from qtrade_agent.store import Store
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import InstitutionKeys
from relay.protocol import envelope
from relay.wechat_capture import make_payload, capture_paths
from server.wechat_capture_transport import CaptureTransport
from test_wechat_capture_contract_20261027 import GROUP, NOW, UID, Queues, grant
from tests.acceptance.test_spec_replica_retention_20261102 import BODY, DAY, ingest, cleanup


@pytest.mark.parametrize("restart", [False, True])
def test_disabled_grant_local_replicas_expire_without_remote_io(tmp_path, restart):
    clock = [NOW]
    store_path = tmp_path / "agent.sqlite3"
    store = Store(str(store_path), clock=lambda: int(clock[0] * 1000)).open()
    store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
    keys = InstitutionKeys.from_auth(GatewayAuth("synthetic-retention", b"0123456789abcdef"))
    g = grant(owner_user_id=keys.owner_id)
    queues = Queues()
    path = tmp_path / "grant.json"
    path.write_text(json.dumps({"schema_version": 1, "grants": [g.as_dict()]}))
    path.chmod(0o600)
    host = SimpleNamespace(root=tmp_path / "local-owner", keys=keys, workbench=g.workbench_id,
                           store=store, client=queues.client, clock=lambda: clock[0],
                           media_provider=lambda event: {"media_state": "pending", "media": [], "attachments": []},
                           rows=lambda: store.list_accounts(channel="wechat"), online=lambda *args: True)
    coordinator = open_capture_coordinator(host, grant_path=str(path))
    try:
        coordinator.tick()
        assert coordinator.error is None
        producer = coordinator.producers[g.grant_id]
        payload = make_payload(g, "capture_ready", nonce=producer.nonce, lease_until=clock[0] + 60,
                               active_native_ids=[GROUP])
        producer.accept_manifest(envelope(producer.adapter.binding, "manifest", payload,
                                           message_id="ready-synthetic", created_at=clock[0], expires_at=clock[0] + 60))
        ingest(store, clock)
        coordinator.tick()
        assert coordinator.error is None
        with sqlite3.connect(producer.path) as db:
            assert BODY in db.execute("SELECT event FROM capture_message").fetchone()[0]
        # An unrelated SQLite file must not be discovered or rewritten.
        foreign = tmp_path / "unrelated-history.sqlite3"
        with sqlite3.connect(foreign) as db:
            db.execute("CREATE TABLE history(body TEXT)")
            db.execute("INSERT INTO history VALUES(?)", (BODY,))
        foreign_before = foreign.read_bytes()
        path.write_text(json.dumps({"schema_version": 1, "grants": []}))
        clock[0] += 31 * DAY
        cleanup(store, clock, tmp_path)
        network_before = list(queues.uploads)
        if restart:
            store.close()
            store = Store(str(store_path), clock=lambda: int(clock[0] * 1000)).open()
            host.store = store
            coordinator = open_capture_coordinator(host, grant_path=str(path))
        coordinator.tick()
        assert coordinator.error is None
        with sqlite3.connect(producer.path) as db:
            content = "\n".join(str(row[0]) for table, column in (
                ("capture_message", "event"), ("capture_outbox", "payload"), ("capture_rejected", "snapshot"))
                for row in db.execute(f"SELECT {column} FROM {table}"))
        assert BODY not in content, "grant removal abandoned a previously verified local owner"
        assert queues.uploads == network_before, "local expiry must not contact the retired consumer"
        assert foreign.read_bytes() == foreign_before
    finally:
        store.close()


@pytest.mark.parametrize("replacement", ["database", "symlink-root"])
def test_retired_cleanup_does_not_claim_a_replaced_or_linked_root(tmp_path, replacement):
    clock = [NOW]
    store = Store(":memory:", clock=lambda: int(clock[0] * 1000)).open()
    store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
    keys = InstitutionKeys.from_auth(GatewayAuth("synthetic-retention", b"0123456789abcdef"))
    g = grant(owner_user_id=keys.owner_id)
    queues = Queues()
    path = tmp_path / "grant.json"
    path.write_text(json.dumps({"schema_version": 1, "grants": [g.as_dict()]}))
    path.chmod(0o600)
    host = SimpleNamespace(root=tmp_path / "local-owner", keys=keys, workbench=g.workbench_id,
                           store=store, client=queues.client, clock=lambda: clock[0], media_provider=None,
                           rows=lambda: store.list_accounts(channel="wechat"), online=lambda *args: True)
    coordinator = open_capture_coordinator(host, grant_path=str(path))
    try:
        coordinator.tick()
        assert coordinator.error is None
        producer = coordinator.producers[g.grant_id]
        # Known scope text is present in a genuine producer; the path is then
        # replaced. Matching JSON alone must not make the replacement owned.
        ingest(store, clock)
        producer._stage(store.con.execute("SELECT id FROM messages").fetchone()[0],
                        store.capture_source_bounds()[1], False)
        if replacement == "database":
            substitute = tmp_path / "substitute.sqlite3"
            with producer.db() as source, sqlite3.connect(substitute) as target:
                source.backup(target)
            os.replace(substitute, producer.path)
            protected = producer.path
        else:
            moved = tmp_path / "moved-owned-root"
            producer.root.rename(moved)
            producer.root.symlink_to(moved, target_is_directory=True)
            protected = moved / "capture.sqlite3"
        before = protected.read_bytes()
        path.write_text(json.dumps({"schema_version": 1, "grants": []}))
        clock[0] += 31 * DAY
        coordinator = open_capture_coordinator(host, grant_path=str(path))
        coordinator.tick()
        assert protected.read_bytes() == before
    finally:
        store.close()


def test_upgrade_preserves_explicitly_authorized_legacy_producer_without_new_registry(tmp_path):
    clock = [NOW]
    store = Store(":memory:", clock=lambda: int(clock[0] * 1000)).open()
    store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
    keys = InstitutionKeys.from_auth(GatewayAuth("synthetic-retention", b"0123456789abcdef"))
    g = grant(owner_user_id=keys.owner_id)
    queues = Queues()
    path = tmp_path / "grant.json"
    path.write_text(json.dumps({"schema_version": 1, "grants": [g.as_dict()]}))
    path.chmod(0o600)
    host = SimpleNamespace(root=tmp_path / "local-owner", keys=keys, workbench=g.workbench_id,
                           store=store, client=queues.client, clock=lambda: clock[0], media_provider=None,
                           rows=lambda: store.list_accounts(channel="wechat"), online=lambda *args: True)
    root = host.root / "wechat-capture" / g.grant_id
    paths = capture_paths(g)
    adapter = CaptureTransport(keys.binding(g.workbench_id, UID, channel="wechat"),
                               queues.client(paths["capture_down"]), queues.client(paths["capture_up"]),
                               root / "publication.sqlite3", role="collector", institution_owner=keys.owner_id,
                               clock=lambda: clock[0])
    try:
        # A legitimate pre-upgrade database has the original grant/source-kind
        # metadata, but no newly introduced retained-owner registry.
        legacy = WechatCaptureProducer(store=store, grant=g, adapter=adapter, root=root, clock=lambda: clock[0])
        ingest(store, clock)
        before = [tuple(row) for row in store.con.execute("SELECT * FROM native_capture_source")]
        coordinator = open_capture_coordinator(host, grant_path=str(path))
        coordinator.tick()
        assert coordinator.error is None, "new cleanup bookkeeping disabled an explicitly authorized old producer"
        assert g.grant_id in coordinator.producers
        assert [tuple(row) for row in store.con.execute("SELECT * FROM native_capture_source")] == before
        with legacy.db() as db:
            assert db.execute("SELECT value FROM capture_meta WHERE key='grant'").fetchone()[0] == g.grant_id
    finally:
        store.close()
