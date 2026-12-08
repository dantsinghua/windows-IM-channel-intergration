"""Execution expiry does not replace the configured command-data lifetime."""
import sqlite3

import pytest

from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from relay.file_gateway import DownloadedFile
from relay.protocol import envelope
from test_spec_replica_depth_20261102 import local, START, DAY, BODY
import asyncio


def _stage_on_active_receiver(host, transport, *args, **kwargs):
    # Generate the durable source while the real receiver can consume it.
    # No background worker is left connected to the later retirement exercise.
    async def stage():
        await host.start()
        try:
            return transport.poll(*args, **kwargs)
        finally:
            await host.stop()

    return asyncio.run(stage())


@pytest.mark.parametrize("age,body_retained", [(121, True), (4 * DAY, True), (8 * DAY, False)])
def test_command_replicas_use_command_retention_not_execution_or_message_ttl(local, monkeypatch, age, body_retained):
    binding = local.transport.binding
    command = {"kind": "send_text", "op": "send_text", "owner_user_id": binding.owner_user_id, "account_uid": binding.account_uid,
        "workbench_id": binding.workbench_id, "command_id": "synthetic-command-lifetime",
        "account_epoch": local.store.native_identity("qd90").get("epoch", 0), "peer_id": "synthetic-peer", "control_version": 1, "content_hash": "a" * 64,
        "text": BODY, "created_at": START, "expires_at": START + 120,
        "transport": "oss", "business_version": "2.2", "source_watermark": 0}
    data = envelope(binding, "command", command, message_id=command["command_id"],
        command_id=command["command_id"], peer_id=command["peer_id"],
        content_hash=command["content_hash"], control_version=1,
        created_at=START, expires_at=START + 120)
    files = [DownloadedFile("synthetic-command-lifetime.bin", local.transport.codec.pack(data))]
    monkeypatch.setattr(local.transport.inbound, "download",
                        lambda: files.pop(0) if files else None, raising=False)
    received = _stage_on_active_receiver(local.host, local.transport)
    assert len(received) == 1
    native_calls = []

    def uncertain_native(value):
        native_calls.append(value["command_id"])
        return {"status": "unknown", "evidence": "synthetic-native-uncertainty"}

    assert local.host.ledger.execute(command, uncertain_native)["status"] == "unknown"
    publication, receiver = local.transport.store.path, local.host.ledger.path
    with sqlite3.connect(publication) as db:
        controls = {table: list(db.execute(f"SELECT * FROM {table}"))
                    for table in ("tx_source", "tx_cursor")}
    with sqlite3.connect(receiver) as db:
        original = tuple(db.execute("SELECT command_id,fingerprint,status FROM rx_command").fetchone())
    local.store.patch_account("qd90", retention_days=1)
    local.now[0] = START + age
    MaintenanceService(local.store,
        cfg=RetentionConfig(messages_days=3, commands_days=7), data_dir=str(local.root),
        disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()
    assert native_calls == [command["command_id"]]
    with sqlite3.connect(publication) as db:
        for table, before in controls.items():
            assert list(db.execute(f"SELECT * FROM {table}")) == before
        assert db.execute("SELECT acked FROM tx_message").fetchone()[0] == 0
        payload = db.execute("SELECT data FROM tx_message").fetchone()[0]
        blob = db.execute("SELECT blob FROM fg_download WHERE name='synthetic-command-lifetime.bin'").fetchone()[0]
    with sqlite3.connect(receiver) as db:
        assert tuple(db.execute("SELECT command_id,fingerprint,status FROM rx_command").fetchone()) == original
        stored = db.execute("SELECT command_json FROM rx_command").fetchone()[0]
    assert (bool(blob), BODY in payload, BODY in stored) == (body_retained,) * 3, \
        "authenticated command copies did not inherit commands_days from the original command creation time"
