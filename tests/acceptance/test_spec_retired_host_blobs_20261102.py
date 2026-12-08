"""Daily retention must reach owned transport copies after the host disappears.

Reuse the independent real-host fixture; only its remote gateway is synthetic.
No cleanup API, live credentials or reconstructed transport is supplied to
MaintenanceService. Control evidence must survive disposal of body bytes.
"""
import asyncio
import gc
import json
import sqlite3
import weakref

import pytest

from test_spec_replica_depth_20261102 import (
    BODY, DAY, local, observe,
)
from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from qtrade_agent.store import Store
from test_spec_command_replica_lifetime_20261103 import _stage_on_active_receiver


def test_daily_cleanup_erases_authenticated_download_without_reopening_transport(local, monkeypatch):
    from relay.file_gateway import DownloadedFile
    from relay.protocol import envelope

    binding = local.transport.binding
    now = local.now[0]
    command = {"kind": "send_text", "op": "send_text", "account_epoch": local.store.native_identity("qd90").get("epoch", 0),
        "owner_user_id": binding.owner_user_id, "account_uid": binding.account_uid,
        "workbench_id": binding.workbench_id, "command_id": "synthetic-retired-command",
        "peer_id": "synthetic-peer", "control_version": 1,
        "content_hash": "a" * 64, "text": BODY, "created_at": now,
        "expires_at": now + 120, "transport": "oss",
        "business_version": "2.2", "source_watermark": 0}
    data = envelope(binding, "command", command, message_id=command["command_id"],
        command_id=command["command_id"], peer_id=command["peer_id"],
        content_hash=command["content_hash"], control_version=1,
        created_at=now, expires_at=now + 120)
    files = [DownloadedFile("synthetic-command.bin", local.transport.codec.pack(data))]
    monkeypatch.setattr(local.transport.inbound, "download",
                        lambda: files.pop(0) if files else None, raising=False)
    received = _stage_on_active_receiver(local.host, local.transport)
    assert len(received) == 1 and received[0]["envelope"]["payload"]["text"] == BODY
    path = local.transport.store.path
    with sqlite3.connect(path) as db:
        controls = {table: list(db.execute(f"SELECT * FROM {table}"))
                    for table in ("tx_source", "tx_cursor")}
        downloads = list(db.execute("SELECT seq,state,name,code,received_at FROM fg_download"))
        assert db.execute("SELECT count(*) FROM fg_download WHERE blob IS NOT NULL").fetchone()[0] == 1
    local.owner.hosts[("qd90", "10001")] = local.host
    local.store.set_account_state("qd90", "stopped")
    asyncio.run(local.owner.reconcile_accounts())
    host_ref, transport_ref = weakref.ref(local.host), weakref.ref(local.transport)
    local.host = local.transport = local.owner = None
    gc.collect()
    assert host_ref() is None and transport_ref() is None
    local.store.close()
    local.now[0] += 31 * DAY
    reopened = Store(str(local.root / "agent.db"),
                     clock=lambda: int(local.now[0] * 1000)).open()
    try:
        MaintenanceService(reopened, cfg=RetentionConfig(), data_dir=str(local.root),
            disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()
        with sqlite3.connect(path) as db:
            for table, before in controls.items():
                assert list(db.execute(f"SELECT * FROM {table}")) == before
            assert list(db.execute("SELECT seq,state,name,code,received_at FROM fg_download")) == downloads
            assert db.execute("SELECT acked FROM tx_message").fetchone()[0] == 0
            assert not db.execute("SELECT blob FROM fg_download WHERE name='synthetic-command.bin'").fetchone()[0], \
                "authenticated retired download survives normal daily cleanup"
    finally:
        reopened.close()


@pytest.mark.parametrize("table,column,control", [
    ("tx_event", "data", "id,seq,original_hash,uploaded,replay"),
    ("tx_packet", "blob", "id,fingerprint,expires,replay"),
    ("ip_delivery", "blob", "id,acked"),
])
def test_daily_cleanup_erases_retired_transport_body_without_live_keys(
    local, table, column, control,
):
    observe(local)
    local.host._flush_native()
    path = local.transport.store.path
    with sqlite3.connect(path) as db:
        before = list(db.execute(f"SELECT {control} FROM {table}"))
        bodies = list(db.execute(f"SELECT {column} FROM {table}"))
    assert len(before) == 1 and bodies[0][0], "must create a real persisted copy"

    local.owner.hosts[("qd90", "10001")] = local.host
    local.store.set_account_state("qd90", "stopped")
    asyncio.run(local.owner.reconcile_accounts())
    assert local.owner.hosts == {}
    host_ref, transport_ref = weakref.ref(local.host), weakref.ref(local.transport)
    local.host = local.transport = local.owner = None
    gc.collect()
    assert host_ref() is None and transport_ref() is None
    local.store.close()
    local.now[0] += 31 * DAY
    reopened = Store(str(local.root / "agent.db"),
                     clock=lambda: int(local.now[0] * 1000)).open()
    try:
        MaintenanceService(reopened, cfg=RetentionConfig(), data_dir=str(local.root),
            disk=FakeDisk(free=100000),
            clock=lambda: int(local.now[0] * 1000)).cleanup_once()
        assert reopened.count_messages("qd90") == 0
        with sqlite3.connect(path) as db:
            assert list(db.execute(f"SELECT {control} FROM {table}")) == before
            remaining = [row[0] for row in db.execute(f"SELECT {column} FROM {table}")]
        if column == "blob":
            assert all(not value for value in remaining), \
                f"{table}: retired encrypted replica survives normal daily cleanup"
        else:
            assert BODY not in json.dumps(remaining), \
                "retired plaintext transport replica survives normal daily cleanup"
    finally:
        reopened.close()
