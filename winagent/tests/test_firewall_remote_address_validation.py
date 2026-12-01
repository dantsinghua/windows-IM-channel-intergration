"""F-01a 入口:``POST /wa/v1/firewall/ensure`` 的 ``lan_remote`` 只收地址,非法值 400 且一条防火墙规则都不动(2026-11-30 整改 T2)。

规格依据(行号为 2026-11-30 main@747d894 文档):
- 02 §3.6 #17 L1972:C/I 令牌、``{lan:true}`` 另建 ``QTrade-Agent-17600-LAN``;#45 L2002 成对删除。
- 04 §2.6.3 L398:``QTrade-Agent-17600-LAN`` 的 ``RemoteAddress`` = **用户填的 CIDR 白名单**;
  L846:``17600`` 只按 CIDR 放行,**绝不放 Any**;A5-19 L1101:``RemoteAddress≠Any``。
- 01 §2.7 L766:P-SET「IP 白名单(CIDR 列表)」。
- 00 §10 / ``errors.HTTP_BY_CODE``:``INVALID_ARGS`` → 400。

本文件只锁「明显不是地址」与「规格点名禁止的 Any」;CIDR 列表的线上格式、单 IP 是否等同 /32、
IPv6、私网限定、``0.0.0.0/0`` 等未写清的口径登记在交接的「规格缺口」,这里不替规格做决定。

接口约定(给实现方):``400``,``code=INVALID_ARGS``,``error.reason="bad_lan_remote"``;
校验在**任何**防火墙后端调用之前完成(17610 那条也不先建)。
"""
from __future__ import annotations

import pytest

from tests._console_credentials import elevated_console_token
from tests.conftest import CONSOLE_TOKEN, INSTALLER_TOKEN, client

LAN_RULE = "QTrade-Agent-17600-LAN"
WSL_RULE = "QTrade-WinAgent-17610-from-WSL"
BAD_REASON = "bad_lan_remote"

HOSTILE_STRINGS = [
    pytest.param("10.0.0.0/8'; Write-Output PWNED; '", id="single-quote-breakout"),
    pytest.param("10.0.0.0/8; Write-Output PWNED", id="semicolon"),
    pytest.param("10.0.0.0/8\nWrite-Output PWNED", id="newline"),
    pytest.param("10.0.0.0/8\r\nWrite-Output PWNED", id="crlf"),
    pytest.param("$(Write-Output PWNED)", id="dollar-subexpression"),
    pytest.param("10.0.0.0/8`; Write-Output PWNED", id="backtick"),
    pytest.param("10.0.0.0/8\u2019; Write-Output PWNED; \u2018", id="smart-quote-breakout"),
    pytest.param('10.0.0.0/8"; Write-Output PWNED; "', id="double-quote"),
    pytest.param("192.168.3.0/24,10.0.0.0/8'; Write-Output PWNED; '", id="list-with-injection"),
    pytest.param("not-an-address", id="non-address-text"),
    pytest.param("Any", id="Any-forbidden-by-04-L846"),
]

NON_STRINGS = [
    pytest.param(17600, id="int"),
    pytest.param(True, id="bool"),
    pytest.param({"cidr": "10.0.0.0/8"}, id="object"),
    pytest.param(["10.0.0.0/8'; Write-Output PWNED; '"], id="array-with-injection"),
]

ROLES = [pytest.param(CONSOLE_TOKEN, id="console"), pytest.param(INSTALLER_TOKEN, id="installer")]


def _assert_bad_lan_remote(r) -> None:
    assert r.status_code == 400, f"期望 400,实际 {r.status_code} {r.text[:300]}"
    body = r.json()
    assert body["ok"] is False and body["code"] == "INVALID_ARGS"
    assert body["error"]["reason"] == BAD_REASON


@pytest.mark.parametrize("token", ROLES)
@pytest.mark.parametrize("lan_remote", HOSTILE_STRINGS)
async def test_hostile_lan_remote_is_400_and_never_reaches_firewall(rig, token, lan_remote):
    await rig.deps.netprobe.refresh()
    async with client(rig, token=token) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": lan_remote})
    _assert_bad_lan_remote(r)
    assert rig.firewall.calls == [], f"非法 lan_remote 仍调用了防火墙后端:{rig.firewall.calls}"
    assert rig.firewall.rules == {}


@pytest.mark.parametrize("token", ROLES)
@pytest.mark.parametrize("lan_remote", NON_STRINGS)
async def test_non_string_lan_remote_is_400_and_never_reaches_firewall(rig, token, lan_remote):
    await rig.deps.netprobe.refresh()
    async with client(rig, token=token) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": lan_remote})
    _assert_bad_lan_remote(r)
    assert rig.firewall.calls == []
    assert rig.firewall.rules == {}


@pytest.mark.parametrize("role", ["elevated-console", "installer"])
async def test_valid_cidr_lan_remote_still_creates_lan_rule(rig, role):
    """04 L398 / A5-19:合法 CIDR 照建 LAN 规则,``RemoteAddress`` = 所填 CIDR。"""
    await rig.deps.netprobe.refresh()
    token = await elevated_console_token(rig) if role == "elevated-console" else INSTALLER_TOKEN
    async with client(rig, token=token) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": "192.168.3.0/24"})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["result"] == "created" and b["rule_name"] == WSL_RULE
    assert b["lan"]["result"] == "created" and b["lan"]["rule_name"] == LAN_RULE
    assert b["lan"]["remote_address"] == "192.168.3.0/24"
    assert rig.firewall.rules[LAN_RULE].remote_address == "192.168.3.0/24"
    assert rig.firewall.rules[LAN_RULE].local_port == 17600


async def test_plain_ensure_without_lan_is_unchanged(rig):
    """#17 L1972 不带 lan 的主路径(安装器 / P-ENV 修复 / H16 刷新)不受新校验影响。"""
    await rig.deps.netprobe.refresh()
    async with client(rig, token=INSTALLER_TOKEN) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={})
    assert r.status_code == 200
    b = r.json()
    assert b["result"] == "created" and b["remote_address"] == "172.23.16.0/20" and "lan" not in b
    assert set(rig.firewall.rules) == {WSL_RULE}
