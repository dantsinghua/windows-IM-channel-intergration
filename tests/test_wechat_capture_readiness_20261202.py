"""Exercise the collector-created transport and matching peer with isolated queues."""

import json
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

from _capture_test_host import open_capture_coordinator
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from qtrade_agent.store import Store
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import InstitutionKeys
from relay.protocol import ProtocolError
from relay.wechat_capture import capture_paths, make_payload, validate_payload
from server.wechat_capture_transport import CaptureTransport
from test_wechat_capture_contract_20261027 import NOW, UID, Queues, emit_image, grant


@pytest.fixture
def collector(tmp_path):
    clock, online = [NOW], [True]
    store = Store(str(tmp_path / "agent.sqlite3"), clock=lambda: int(clock[0] * 1000)).open()
    store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
    keys = InstitutionKeys.from_auth(GatewayAuth("synthetic-capture-readiness", b"0123456789abcdef"))
    scope, queues = grant(owner_user_id=keys.owner_id), Queues()
    grant_path = tmp_path / "grant.json"
    grant_path.touch(mode=0o600)

    def select(*grants):
        grant_path.write_text(json.dumps({"schema_version": 1, "grants": [g.as_dict() for g in grants]}))

    select(scope)
    host = SimpleNamespace(
        root=tmp_path / "owned", keys=keys, workbench=scope.workbench_id, store=store,
        rows=lambda: store.list_accounts(channel="wechat"), client=queues.client, media_provider=None,
        clock=lambda: clock[0], online=lambda account, uid: online[0] and (account, uid) == ("wx94", UID),
    )
    coordinator = open_capture_coordinator(host, grant_path=str(grant_path))

    def peer(selection=scope):
        paths = capture_paths(selection)
        participant = CaptureTransport(
            keys.binding(selection.workbench_id, selection.account_uid, channel="wechat"),
            queues.client(paths["capture_up"]), queues.client(paths["capture_down"]),
            tmp_path / (selection.grant_id + ".sqlite3"), role="service",
            institution_owner=keys.owner_id, clock=host.clock,
        )
        received = []

        def manifest(envelope):
            payload = envelope["payload"]
            validate_payload(payload, selection)
            received.append(payload)
            if payload["op"] == "capture_hello":
                participant.publish_manifest(make_payload(
                    selection, "capture_ready", nonce=payload["nonce"],
                    lease_until=clock[0] + 60, active_native_ids=list(selection.selected_native_ids),
                ))

        participant.manifest_handler = manifest
        return participant, received

    try:
        yield SimpleNamespace(coordinator=coordinator, scope=scope, clock=clock, online=online, store=store,
                              queues=queues, peer=peer, select=select)
    finally:
        store.close()


def tick(local):
    local.coordinator.tick()
    assert local.coordinator.error is None, local.coordinator.error


def handshake(local, participant, received):
    tick(local)
    assert participant.poll(limit=4) == []
    assert [item["op"] for item in received] == ["capture_hello"]
    tick(local)
    assert local.coordinator.status()["workers"][0]["ready"] is True


def test_authorized_online_coordinator_handshakes_before_sending_capture(collector):
    participant, received = collector.peer()
    tick(collector)
    emit_image(collector.store)
    tick(collector)
    assert participant.poll(limit=4) == []
    assert [item["op"] for item in received] == ["capture_hello"]

    tick(collector)
    assert collector.coordinator.status()["workers"][0]["ready"] is True
    assert participant.poll(limit=4) == []
    facts = [item["event"] for item in received if item["op"] == "capture_fact"]
    assert len(facts) == 1
    assert facts[0]["native_account_uid"] == UID


def test_offline_runtime_pauses_unacknowledged_fact_until_online_again(collector):
    participant, received = collector.peer()
    handshake(collector, participant, received)
    emit_image(collector.store)
    tick(collector)
    adapter = collector.coordinator.producers[collector.scope.grant_id].adapter
    path = capture_paths(collector.scope)["capture_up"]
    packets = collector.queues.rows[path]
    sent = next(item for item in packets if participant.codec.unpack(item.content)["payload"]["op"] == "capture_fact")
    delivery_id = participant.codec.unpack(sent.content)["message_id"]
    packets.clear()  # The synthetic peer has taken the packet, with no return ACK.

    collector.online[0] = False
    collector.clock[0] += 31
    adapter.retry_data()
    with adapter.store.db() as db:
        assert tuple(db.execute("SELECT attempts,acked FROM ip_delivery WHERE id=?", (delivery_id,)).fetchone()) == (1, 0)
    assert not any(participant.codec.unpack(item.content)["message_id"] == delivery_id for item in packets)

    collector.online[0] = True
    adapter.retry_data()
    assert any(item.content == sent.content for item in packets)
    with adapter.store.db() as db:
        assert tuple(db.execute("SELECT attempts,acked FROM ip_delivery WHERE id=?", (delivery_id,)).fetchone()) == (2, 0)


def test_auth_selection_change_blocks_old_transport_and_allows_new_handshake(collector):
    participant, received = collector.peer()
    handshake(collector, participant, received)
    stale = collector.coordinator.producers[collector.scope.grant_id].adapter
    replacement = grant(owner_user_id=collector.scope.owner_user_id, selection_version=2,
                        selected_native_ids=("other-synthetic@chatroom",))
    collector.select(replacement)

    uploads = collector.queues.uploads.copy()
    with pytest.raises((ProtocolError, RuntimeError)):
        stale.publish_manifest(make_payload(collector.scope, "capture_hello", nonce="a" * 32))
    assert collector.queues.uploads == uploads
    with pytest.raises((ProtocolError, RuntimeError)):
        stale.poll(limit=4)

    new_peer, newly_received = collector.peer(replacement)
    handshake(collector, new_peer, newly_received)
    assert collector.scope.grant_id not in collector.coordinator.producers
    assert newly_received[0]["selection_version"] == 2


@pytest.mark.parametrize("restart", [False, True], ids=["stopped", "restarted"])
async def test_stale_capture_transport_cannot_publish_or_poll_after_host_stop(collector, tmp_path, monkeypatch, restart):
    source = collector.coordinator.host
    monkeypatch.setenv("QTRADE_WECHAT_CAPTURE_GRANTS", collector.coordinator.grant_path)
    host = InstitutionCollectorHost(
        store=collector.store, bus=None, loop=None, keys=source.keys, config={"workbench_name": "fixture"},
        settings=SimpleNamespace(workbench_id=source.workbench, saved=lambda: None),
        data_dir=tmp_path / "service", legacy_inbox_disabled=lambda: True,
        friends_provider=None, organization_provider=None, client_factory=source.client, clock=source.clock,
    )
    # Drive capture ticks explicitly; the unrelated account and directory workers stay idle.
    for name in ("reconcile_accounts", "_presence_loop", "_contacts_loop", "_capture_loop"):
        monkeypatch.setattr(host, name, AsyncMock())
    monkeypatch.setattr(host.publisher, "directory", lambda rows: None)
    monkeypatch.setattr(host, "online", source.online)
    await host.start()
    try:
        collector.coordinator = host.capture
        participant, received = collector.peer()
        handshake(collector, participant, received)
        original = host.capture.producers[collector.scope.grant_id]
        old = original.adapter
        await host.stop()
        if restart:
            await host.start()
            collector.coordinator = host.capture
            received.clear()
            handshake(collector, participant, received)
        uploads = list(collector.queues.uploads)
        with pytest.raises((ProtocolError, RuntimeError), match="CAPTURE_PUBLICATION_NOT_AUTHORIZED|COLLECTOR_NOT_READY"):
            old.publish_manifest(make_payload(collector.scope, "capture_hello", nonce="c" * 32))
        with pytest.raises(RuntimeError, match="COLLECTOR_NOT_READY"):
            old.poll(limit=4)
        ready = make_payload(collector.scope, "capture_ready", nonce=original.nonce,
                             lease_until=collector.clock[0] + 30,
                             active_native_ids=list(collector.scope.selected_native_ids))
        lease_before = original.ready_until
        with pytest.raises(RuntimeError, match="COLLECTOR_NOT_READY"):
            original.accept_manifest({"payload": ready})
        assert original.ready_until == lease_before
        assert collector.queues.uploads == uploads
    finally:
        await host.stop()
