from contextlib import closing

import pytest

from qtrade_agent.adapters.qidian.maindb import AdbMainDb
from qtrade_agent.adapters.qidian.poll import QidianAccountView, QidianPoller
from qtrade_agent.alerts import Alerts, QIDIAN_DB_UNAVAILABLE
from qtrade_agent.config import AgentConfig
from qtrade_agent.events import Events
from qtrade_agent.store import Store


@pytest.mark.parametrize(
    "previously_seen, probe_status, rounds, reason, os_error",
    [
        (False, "EACCES", 3, "open_failed", "EACCES"),
        (False, "0", 12, "not_found", None),
        (True, "0", 3, "not_found", None),
    ],
    ids=["access-denied", "not-created-yet", "missing-after-seen"],
)
def test_fixed_target_diagnostic_reaches_alert(
    monkeypatch, previously_seen, probe_status, rounds, reason, os_error
):
    uid = "910000001"
    reader = AdbMainDb("synthetic-device", uid)
    # 仅替代已配置目标的设备端元数据回包，告警仍走实际事件表。
    replies = iter((["1"] if previously_seen else []) + [probe_status] * rounds)

    def metadata_only(command):
        assert reader.path in command and "sqlite3" not in command
        return next(replies)

    monkeypatch.setattr(reader, "_shell", metadata_only)
    with closing(Store(":memory:").open()) as store:
        account = store.create_account(channel="qidian", label="test", login_mode="manual", quota_mb=2560)
        acct = QidianAccountView(account["id"], "running", uid)
        events = Events(store)
        poller = QidianPoller(
            store=store, events=events, alerts=Alerts(events, clock=lambda: 1000),
            cfg=AgentConfig(), h13_firing=lambda: False, clock=lambda: 1000,
            maindb_factory=lambda _uid, _acct: reader,
        )
        if previously_seen:
            poller.poll_maindb(acct, only_sessions=[])
        for _ in range(rounds - 1):
            poller.poll_maindb(acct)
        assert store.list_events("alert", acct.id) == []

        poller.poll_maindb(acct)
        assert next(replies, None) is None
        rows = store.list_events("alert", acct.id)
        assert len(rows) == 1, f"expected one {reason} alert after {rounds} full polls"
        alert = rows[0]["payload"]
        assert (alert["code"], alert["state"]) == (QIDIAN_DB_UNAVAILABLE, "firing")
        assert alert["evidence"]["reason"] == reason
        if os_error is None:
            assert "os_error" not in alert["evidence"]
        else:
            assert alert["evidence"]["os_error"] == os_error
