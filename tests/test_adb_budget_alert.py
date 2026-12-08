"""Shared ADB budget incidents through the regular health probe, using FakeAdb."""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from tests.conftest import make_rig
from tests.test_release_recovery_boundaries import failed_rounds, qidian


KEY = "recovery.adb.16000"
CODE = "ADB_SELFHEAL_EXHAUSTED"
SUBJECT = "adb:16000"


@pytest.fixture
async def recovered_device(tmp_path):
    rig, aid = await qidian(tmp_path)
    try:
        await failed_rounds(rig, 7)
        assert rig.agent.alerts.is_firing(CODE, SUBJECT)
        rig.adb.state[rig.agent.healthloop._serial(rig.store.get_account_full(aid))] = "device"
        rig.adb.calls.clear()
        yield rig
    finally:
        rig.store.close()


def resolved_events(rig):
    return rig.store.con.execute(
        """SELECT COUNT(*) FROM events_outbox WHERE target='ws'
           AND json_extract(payload_json,'$.code')=? AND json_extract(payload_json,'$.subject')=?
           AND json_extract(payload_json,'$.state')='resolved'""", (CODE, SUBJECT)
    ).fetchone()[0]


@pytest.mark.parametrize("budget", ["aged", "malformed", "future", "zero"])
async def test_healthy_probe_rechecks_budget_without_spending_it(recovered_device, monkeypatch, budget):
    rig = recovered_device
    loop = rig.agent.healthloop
    history = rig.store.settings_get(KEY)
    assert len(history) == 3
    rig.clock.set_ms(history[0] + 3_600_000 - 1)
    if budget == "malformed":
        rig.store.settings_set(KEY, {"invalid": True})
    elif budget == "future":
        rig.store.settings_set(KEY, [rig.clock() + 60_000])
    elif budget == "zero":
        loop.cfg = replace(loop.cfg, health=replace(loop.cfg.health, adb_selfheal_max_per_hour=0))

    before = rig.store.settings_get(KEY)
    reserve = Mock(wraps=rig.store.reserve_recovery_attempt)
    monkeypatch.setattr(rig.store, "reserve_recovery_attempt", reserve)
    sql = []
    rig.store.con.set_trace_callback(sql.append)
    await loop.check_adb()
    assert rig.agent.alerts.is_firing(CODE, SUBJECT)
    rig.clock.advance(1)
    if budget == "zero":
        rig.clock.set_ms(history[-1] + 3_600_000)
    await loop.check_adb()
    await loop.check_adb()

    assert rig.agent.alerts.is_firing(CODE, SUBJECT) == (budget != "aged")
    assert resolved_events(rig) == int(budget == "aged")
    reserve.assert_not_called()
    assert rig.store.settings_get(KEY) == before
    assert not any(KEY in stmt and stmt.lstrip().upper().startswith(
        ("UPDATE", "INSERT", "DELETE", "REPLACE")) for stmt in sql)
    assert not {"kill_server", "reconnect_all", "disconnect", "connect"}.intersection(
        op for op, _ in rig.adb.calls)


async def test_reopened_agent_resolves_the_persisted_alert_once(tmp_path):
    first, aid = await qidian(tmp_path)
    try:
        await failed_rounds(first, 7)
        assert first.agent.alerts.is_firing(CODE, SUBJECT)
        history = first.store.settings_get(KEY)
        cfg, clock = first.agent.cfg, first.clock
        serial = first.agent.healthloop._serial(first.store.get_account_full(aid))
    finally:
        first.store.close()

    rig = make_rig(tmp_path, cfg=cfg, clock=clock)
    try:
        await rig.adb.connect(serial)
        rig.adb.calls.clear()
        clock.set_ms(history[0] + 3_600_000 - 1)
        await rig.agent.healthloop.check_adb()
        assert resolved_events(rig) == 0
        clock.advance(1)
        await rig.agent.healthloop.check_adb()
        await rig.agent.healthloop.check_adb()
        assert resolved_events(rig) == 1
        assert rig.store.settings_get(KEY) == history
        assert "kill_server" not in dict(rig.adb.calls)
    finally:
        rig.store.close()
