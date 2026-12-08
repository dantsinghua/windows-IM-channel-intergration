import logging
from dataclasses import replace
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from qtrade_agent.adapters.qidian.maindb import MainDb, MainDbError
from qtrade_agent.config import AgentConfig


@pytest.mark.asyncio
async def test_scheduled_full_poll_is_visible_only_in_authenticated_health(tmp_path, monkeypatch, caplog):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "runtime"))
    from station import StationApp

    uid, token = "910000001", token_urlsafe()
    now = 1_700_000_000_000
    reader = Mock(spec_set=MainDb)
    caplog.set_level(logging.INFO)
    cfg = AgentConfig()
    cfg = replace(cfg, device_profiles=replace(cfg.device_profiles, library=str(tmp_path / "profiles.json")))
    agent = StationApp(
        cfg, expected_uid=uid, reporting_seed={}, capacity_file=None, device_probe=None,
        business_ui_factory=None, containers=object(), adb=object(), wsl_total_mb=8192, winagent_token="",
        data_dir=str(tmp_path), db_path=str(tmp_path / "station.db"), clock=lambda: now,
        maindb_factory=lambda _uid, _account: reader,
    ).open()
    try:
        agent.store.create_account(channel="qidian", label="test", login_mode="manual", quota_mb=2560)
        agent.store.transition("qd01", "running", self_uid=uid)
        agent.store.api_client_create(app_id="observer", name="test", auth_kind="bearer", level="read", token=token)
        # 机构 Host 已配置。保留站点在原有 online 判断外加的物理证明有效期检查。
        agent.xunjia_v22_host = SimpleNamespace(
            online=lambda *_: True, observe=lambda **_: None, _vm_claim_replay=True, hosts={}, _make_host=None,
        )
        agent._collector_configured = True
        await agent._configure_xunjia_v22()
        transport = httpx.ASGITransport(app=agent.create_api(), client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://isolated.test") as client:
            url = "/api/v1/system/health"
            public = await client.get(url)
            assert public.status_code == 200 and "qidian_full_poll" not in public.json()

            async def run_and_read():
                await agent.scheduler.run_once("qidian_poll_all")
                response = await client.get(url, headers={"Authorization": "Bearer " + token})
                assert response.status_code == 200
                return response.json()

            skipped = await run_and_read()
            assert skipped["scheduler"]["qidian_poll_all"]["runs"] == 1
            trace = skipped["qidian_full_poll"]
            assert (trace["state"], trace["skip_reason"], trace["last_read_attempt_ms"]) == ("skipped", "native_offline", None)
            reader.exists.assert_not_called()

            now += 1000
            agent.proof_until = now / 1000 + 30
            reader.exists.side_effect = MainDbError("open_failed", os_error="EACCES")
            trace = (await run_and_read())["qidian_full_poll"]
            assert (trace["state"], trace["last_read_attempt_ms"], trace["bootstrap_ms"]) == ("failed", now, None)
            assert (trace["last_failure_reason"], trace["last_failure_os_error"]) == ("open_failed", "EACCES")

            now += 1000
            with monkeypatch.context() as patch:
                patch.setattr(agent.xunjia_v22_host, "online", Mock(side_effect=RuntimeError("selection unavailable")))
                interrupted = await run_and_read()
            assert interrupted["scheduler"]["qidian_poll_all"]["errors"] == 1
            before_read = interrupted["qidian_full_poll"]
            assert before_read["state"] == "interrupted"
            for key in ("last_read_attempt_ms", "last_failure_ms", "last_failure_reason", "last_failure_os_error"):
                assert before_read[key] == trace[key]
            reader.exists.assert_called_once_with()

            now += 1000
            reader.exists.side_effect = None
            reader.exists.return_value = True
            reader.list_message_tables.return_value = []
            trace = (await run_and_read())["qidian_full_poll"]
            assert (trace["state"], trace["last_read_success_ms"], trace["bootstrap_ms"]) == ("ok", now, now)
            assert reader.exists.call_count == 2

            marker = "synthetic-private-parse-value"
            reader.list_message_tables.side_effect = ValueError(marker)
            failed = await run_and_read()
            assert failed["scheduler"]["qidian_poll_all"]["errors"] == 2
            assert failed["qidian_full_poll"]["last_failure_reason"] == "reader_error"
            assert marker not in str(failed) and marker not in caplog.text

            bad_reason = "synthetic-private-unregistered-reason"
            reader.list_message_tables.side_effect = MainDbError(bad_reason)
            for _ in range(3):
                failed = await run_and_read()
                assert failed["qidian_full_poll"]["last_failure_reason"] == "reader_error"
                assert bad_reason not in str(failed)
            alerts = [row["payload"] for row in agent.store.list_events("alert", "qd01")]
            assert any(a["code"] == "QIDIAN_DB_UNAVAILABLE" and a["state"] == "firing"
                       and a["evidence"]["reason"] == "open_failed" for a in alerts)
            assert bad_reason not in str(alerts) and bad_reason not in caplog.text
    finally:
        agent.store.close()
