"""M2 durable ownership must distinguish device renumbering from filesystem replacement.

Only OS metadata is injected; no real remount, WSL restart or service operation.
"""
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from qtrade_agent.ossbox.capture import WechatCaptureCoordinator
from qtrade_agent.store import Store
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import InstitutionKeys
from test_wechat_capture_contract_20261027 import NOW, UID, Queues, grant
from tests.acceptance.test_spec_replica_retention_20261102 import BODY, DAY, ingest, cleanup


@pytest.mark.parametrize("change", ["device-number", "filesystem-id"])
def test_retained_owner_uses_persistent_filesystem_identity_across_reopen(tmp_path, monkeypatch, change):
    clock = [NOW]
    store_path = tmp_path / "agent.sqlite3"
    store = Store(str(store_path), clock=lambda: int(clock[0] * 1000)).open()
    store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
    keys = InstitutionKeys.from_auth(GatewayAuth("synthetic-volume", b"0123456789abcdef"))
    g, queues = grant(owner_user_id=keys.owner_id), Queues()
    path = tmp_path / "grant.json"
    path.write_text(json.dumps({"schema_version": 1, "grants": [g.as_dict()]}))
    path.chmod(0o600)
    root = tmp_path / "local-owner"
    host = SimpleNamespace(root=root, keys=keys, workbench=g.workbench_id, store=store,
                           client=queues.client, clock=lambda: clock[0], media_provider=None,
                           rows=lambda: store.list_accounts(channel="wechat"), online=lambda *args: True)
    try:
        coordinator = WechatCaptureCoordinator(host, grant_path=str(path))
        coordinator.tick()
        assert coordinator.error is None
        producer = coordinator.producers[g.grant_id]
        msg = ingest(store, clock)
        producer._stage(msg.id, store.capture_source_bounds()[1], False)
        with producer.db() as db:
            assert BODY in db.execute("SELECT event FROM capture_message").fetchone()[0]
        path.write_text(json.dumps({"schema_version": 1, "grants": []}))
        clock[0] += 31 * DAY
        cleanup(store, clock, tmp_path)
        store.close()
        real_stat, real_statvfs = os.stat, os.statvfs

        def local(p):
            return not isinstance(p, int) and Path(os.path.abspath(p)).is_relative_to(root)

        def observe_stat(p, *args, **kwargs):
            value = real_stat(p, *args, **kwargs)
            if change != "device-number" or not local(p):
                return value
            fields = list(value)
            fields[2] += 4096
            regular = {"st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid", "st_size", "st_atime", "st_mtime", "st_ctime"}
            extra = {n: getattr(value, n) for n in dir(value) if n.startswith("st_") and n not in regular}
            return os.stat_result(fields, extra)

        def observe_filesystem(p):
            value = real_statvfs(p)
            if change != "filesystem-id" or not local(p):
                return value
            fields = {n: getattr(value, n) for n in dir(value) if n.startswith("f_")}
            fields["f_fsid"] ^= 1
            return SimpleNamespace(**fields)

        monkeypatch.setattr(os, "stat", observe_stat)
        monkeypatch.setattr(os, "statvfs", observe_filesystem)
        store = Store(str(store_path), clock=lambda: int(clock[0] * 1000)).open()
        host.store = store
        coordinator = WechatCaptureCoordinator(host, grant_path=str(path))
        uploaded_before = list(queues.uploads)
        coordinator.tick()
        with sqlite3.connect(producer.path) as db:
            content = "\n".join(str(row[0]) for table, column in (
                ("capture_message", "event"), ("capture_outbox", "payload"))
                for row in db.execute(f"SELECT {column} FROM {table}"))
        if change == "device-number":
            assert BODY not in content, "same filesystem and inode were mistaken for a replaced owner after device renumbering"
        else:
            assert BODY in content, "different filesystem was claimed solely because device number and inode matched"
        assert queues.uploads == uploaded_before
    finally:
        store.close()
