"""F-01 端到端:「Agent 令牌拿到控制台身份 → 以控制台身份提交恶意 ``lan_remote``」整条链在修复后断开(2026-11-30 整改 T2)。

全假后端 + 真 ``WinFirewall`` 脚本生成(``run_text`` / ``subprocess.run`` 只捕获不执行,见
``test_firewall_script_literal_quoting.recorder``)。令牌值全是 ``tests.conftest`` 的合成假值。

规格依据:02 §3.6 L1951(A/C 两把令牌的隔离)、#11 L1965、#17 L1972;05 §2.2.2 L276(``winagent`` 类谁写谁读);
00 §11.1 L425(Agent 令牌只解锁调 ``/wa/v1``);04 §2.6.3 L398 / L846(LAN 规则只按 CIDR 放行)。
"""
from __future__ import annotations

import pytest

from qtrade_winagent.main_svc import load_tokens
from qtrade_winagent.svc import Tokens
from qtrade_winagent.win.firewall import WinFirewall

from tests._console_credentials import elevated_console_token
from tests.conftest import AGENT_TOKEN, CONSOLE_TOKEN, INSTALLER_TOKEN, client
from tests.test_firewall_script_literal_quoting import MARKER, assert_only_literal, channels, recorder  # noqa: F401

MALICIOUS_LAN_REMOTE = "10.0.0.0/8'; Write-Output PWNED; '"


async def _seed_tokens(rig) -> None:
    await rig.deps.vault.put("winagent/agent_token", AGENT_TOKEN, scope="winagent", owner="system", trace_id="seed")
    await rig.deps.vault.put("winagent/console_token", CONSOLE_TOKEN, scope="winagent", owner="system", trace_id="seed")


def _use_real_firewall_script_builder(rig) -> None:
    rig.deps.netprobe._fw = WinFirewall()                   # noqa: SLF001 —— 换成真脚本生成器,进程调用已被 recorder 捕获


def _marker_reached_any_process(rec) -> bool:
    for call in rec.calls:
        scripts, data = channels(call)
        if any(MARKER in s for s in scripts + data) or (call.stdin and MARKER in call.stdin):
            return True
    return False


async def test_agent_token_cannot_turn_into_console_identity_and_inject(rig, recorder):
    await _seed_tokens(rig)
    await rig.deps.netprobe.refresh()
    _use_real_firewall_script_builder(rig)

    # 第 1 环:WSL 侧持 Agent 令牌,读控制台令牌
    async with client(rig, token=AGENT_TOKEN, host="172.23.16.7") as c:
        r = await c.post("/wa/v1/vault/winagent/console_token/read", headers={"X-Trace-Id": "T-CHAIN"})
        assert (await c.post("/wa/v1/firewall/ensure",
                             json={"lan": True, "lan_remote": MALICIOUS_LAN_REMOTE})).status_code == 403
    assert r.status_code == 403, f"第 1 环未断:Agent 令牌读控制台令牌得到 {r.status_code}"
    assert CONSOLE_TOKEN not in r.text
    stolen = r.json().get("value")
    assert stolen is None

    # 第 2 环:即使控制台令牌从别处到手(如 F-01 提到的令牌管道),恶意 lan_remote 也到不了 PowerShell
    async with client(rig, token=CONSOLE_TOKEN) as c:
        r2 = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": MALICIOUS_LAN_REMOTE})
    assert r2.status_code == 400 and r2.json()["code"] == "INVALID_ARGS", r2.text
    assert not _marker_reached_any_process(recorder), "恶意 lan_remote 进入了进程参数或 stdin"
    assert_only_literal(recorder.calls, MALICIOUS_LAN_REMOTE, raised=RuntimeError("rejected at entry"))


@pytest.mark.parametrize("verb", ["put", "delete"])
async def test_agent_cannot_plant_console_token_for_next_boot(rig, verb):
    """写名不受限的那一支:Agent 覆盖/删掉 ``winagent/console_token`` 后,服务重启 ``load_tokens`` 会换控制台身份。"""
    await _seed_tokens(rig)
    planted = "attacker-chosen-console-token-synthetic"
    async with client(rig, token=AGENT_TOKEN) as c:
        if verb == "put":
            r = await c.put("/wa/v1/vault/winagent/console_token", json={"value": planted, "scope": "winagent"})
        else:
            r = await c.delete("/wa/v1/vault/winagent/console_token")
    assert r.status_code == 403, f"Agent {verb} 控制台令牌条目得到 {r.status_code}"

    rig.deps.tokens = Tokens(installer=INSTALLER_TOKEN)      # 模拟服务重启:令牌从 Vault 重新载入
    await load_tokens(rig.deps)
    assert rig.deps.tokens.console == CONSOLE_TOKEN and rig.deps.tokens.agent == AGENT_TOKEN
    async with client(rig, token=planted) as c:
        assert (await c.post("/wa/v1/firewall/ensure", json={})).status_code == 401


async def test_legit_console_lan_rule_still_reaches_firewall_verbatim(rig, recorder):
    """合法路径不变:控制台以 CIDR 开 LAN 规则,值原样作为单一字面量进入 New-NetFirewallRule。"""
    await rig.deps.netprobe.refresh()
    _use_real_firewall_script_builder(rig)
    async with client(rig, token=await elevated_console_token(rig)) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": "192.168.3.0/24"})
    assert r.status_code == 200 and r.json()["lan"]["remote_address"] == "192.168.3.0/24"
    assert_only_literal(recorder.calls, "192.168.3.0/24", raised=None)
