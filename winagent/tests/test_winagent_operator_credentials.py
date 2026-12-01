"""R6-126 credential lifetimes and privilege boundaries on synthetic HTTP and pipe peers."""

from tests._console_credentials import issue_console_credentials
from tests.conftest import CONSOLE_TOKEN, client


async def test_ordinary_console_keeps_daily_operations_without_operator_privilege(rig):
    bundle = await issue_console_credentials(rig)
    assert bundle["agent_token"] == CONSOLE_TOKEN
    assert bundle["winagent_token"] == CONSOLE_TOKEN

    async with client(rig, token=bundle["winagent_token"]) as http:
        assert (await http.get("/wa/v1/health")).status_code == 200
        assert (await http.post("/wa/v1/firewall/ensure", json={})).status_code == 200
        rules = dict(rig.firewall.rules)
        responses = (
            await http.post("/wa/v1/firewall/ensure",
                            json={"lan": True, "lan_remote": "192.0.2.0/24"}),
            await http.delete("/wa/v1/firewall", params={"lan": 1}),
            await http.post("/wa/v1/wsl/kernel/apply", json={"confirm_shutdown": True}),
        )

    assert [(r.status_code, r.json()["error"]["reason"]) for r in responses] == [
        (403, "elevation_required"),
    ] * 3
    assert rig.firewall.rules == rules
    assert rig.wsl.shutdown_calls == 0


async def test_elevated_winagent_credential_is_distinct_and_expires_at_five_minutes(rig):
    rig.clock.auto_step_ms = 0
    now = rig.clock()
    elevated = await issue_console_credentials(rig, elevated=True)
    ordinary = await issue_console_credentials(rig)
    assert elevated["agent_token"] == ordinary["agent_token"] == CONSOLE_TOKEN
    assert ordinary["winagent_token"] == CONSOLE_TOKEN
    assert elevated["winagent_token"] != CONSOLE_TOKEN
    assert elevated["expires_at"] == now + 300_000

    async with client(rig, token=elevated["winagent_token"]) as operator:
        rig.clock.advance(299_999)
        allowed = await operator.post("/wa/v1/firewall/ensure",
                                      json={"lan": True, "lan_remote": "192.0.2.0/24"})
        assert allowed.status_code == 200
        cfg_before_expiry = dict(rig.firewall.rules)
        rig.clock.advance(1)
        expired = await operator.delete("/wa/v1/firewall", params={"lan": 1})
        assert expired.status_code == 401
        assert expired.json()["error"]["reason"] == "bad_token"
        assert rig.firewall.rules == cfg_before_expiry

    async with client(rig, token=ordinary["winagent_token"]) as http:
        assert (await http.get("/wa/v1/health")).status_code == 200
