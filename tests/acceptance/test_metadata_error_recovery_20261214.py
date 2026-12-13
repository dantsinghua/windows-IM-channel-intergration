"""A recovered metadata poll must retire its own alarm, not per-account failures."""
import asyncio
import secrets
from types import SimpleNamespace

import pytest

from qtrade_agent.ossbox import institution_sync
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from relay.gateway_paths import CONTRACT, InstitutionKeys


@pytest.mark.parametrize("scenario", ["published", "unchanged", "persistent", "partial"])
def test_metadata_error_lifetime_is_independent_of_contact_errors(tmp_path, monkeypatch, scenario):
    rows = [{"channel": "qidian", "id": "slot-a", "self_uid": "peer-a", "state": "running"}]
    if scenario == "partial":
        rows.append({**rows[0], "id": "slot-b", "self_uid": "peer-b"})
    uploads, checks = [], []

    def friends(row):
        if row["id"] == "slot-b" and len(checks) == 1:
            raise ValueError("contact unavailable")
        return []

    host = InstitutionCollectorHost(
        store=SimpleNamespace(list_accounts=lambda channel: rows if channel == "qidian" else []),
        bus=None, loop=None, settings=SimpleNamespace(workbench_id="station", state="running"),
        keys=InstitutionKeys("local", "institution-local", secrets.token_bytes(32), secrets.token_bytes(32)),
        config={"contract": CONTRACT, "workbench_name": "station"}, data_dir=tmp_path,
        legacy_inbox_disabled=True, friends_provider=friends, clock=lambda: 1_800_000_000,
        organization_provider=lambda row: {"org_state": "empty", "org": {"departments": [], "members": []}},
        client_factory=lambda path: SimpleNamespace(upload=lambda name, blob: uploads.append(path)),
    )
    host.active = True
    host._lease = object()
    host.errors["directory"] = "UNRELATED"
    if scenario == "unchanged":
        host.metadata_once()
        assert len(uploads) == 2
        uploads.clear()
    else:
        for row in rows:
            host.publisher.request_sync(row["self_uid"])

    # A missing local table causes a real OperationalError in pending_sync.
    with host.publisher.db() as db:
        db.execute("ALTER TABLE sync_request RENAME TO unavailable")

    async def next_poll(event, timeout):
        checks.append((host.status()["errors"], len(uploads)))
        if len(checks) == 1 and scenario != "persistent":
            with host.publisher.db() as db:
                db.execute("ALTER TABLE unavailable RENAME TO sync_request")
        if len(checks) == 3:
            host.active = False

    monkeypatch.setattr(institution_sync, "_wait_for_wake", next_poll)
    asyncio.run(host._contacts_loop())
    error = {"directory": "UNRELATED", "metadata": "OperationalError"}
    healthy = {"directory": "UNRELATED"}
    assert checks[0] == (error, 0)
    if scenario == "persistent":
        assert checks == [(error, 0)] * 3
        return
    assert host.publisher.pending_sync() == []
    if scenario == "partial":
        assert checks[1] == ({**healthy, "contacts:peer-b": "ValueError"}, 2)
        assert checks[2] == (healthy, 3)
    else:
        expected = 0 if scenario == "unchanged" else 2
        assert checks[1:] == [(healthy, expected)] * 2
