"""F-01a 裁决行为:``lan_remote`` 的格式与 ``lan`` 开关组合(安琳 2026-11-30 21:5x 裁决 + 总控 21:59 收口,T2 补充)。

裁决出处:``.codex/full-review-20261130/PROGRESS.md`` 第 6 条(待文档方登记为 R6 新裁决并回写 02 #17 / 04 §2.6.3)。
- 形式:单个字符串、逗号分隔字符串或字符串数组;每项为 IPv4 地址或 IPv4 CIDR。
- 拒绝:``/0``、``Any``/``LocalSubnet`` 等关键字、IPv6、空值与空项、非字符串、注入字符;
  **单地址 ``0.0.0.0``(含 ``0.0.0.0/32``)也拒绝**(总控收口,与 04 L846「绝不放 Any」一致)。不加「仅私网」限制。
- ``lan:true`` 未提供 ``lan_remote`` ⇒ 400 ``bad_lan_remote``,不建任何规则;``lan:false`` 带非法 ``lan_remote`` ⇒ 400。
- 多地址作为 PowerShell 地址列表传给 ``-RemoteAddress``,每项都是单一字面量。

规格背景:04 §2.6.3 L398(LAN 规则 RemoteAddress = 用户填的 CIDR 白名单)、L846(绝不放 Any)、A5-19 L1101;
01 L766(CIDR 列表);02 #17 L1972。错误约定沿用 T2 第一批:``400``、``INVALID_ARGS``、``reason=bad_lan_remote``。
未裁决、本文件不锁:逗号两侧空格、主机位置位的 CIDR(如 ``192.168.3.1/24``)、``lan:false`` 带合法值时是否建 LAN 规则、
多地址时响应里 ``remote_address`` 的表示形式。
"""
from __future__ import annotations

import json
import re
from typing import Optional

import pytest

from qtrade_winagent.win.firewall import WinFirewall

from tests._console_credentials import elevated_console_token
from tests.conftest import CONSOLE_TOKEN, INSTALLER_TOKEN, client
from tests.test_firewall_script_literal_quoting import SQ, assert_only_literal, channels, recorder  # noqa: F401

LAN_RULE = "QTrade-Agent-17600-LAN"
BAD_REASON = "bad_lan_remote"
ROLES = [pytest.param(CONSOLE_TOKEN, id="console"), pytest.param(INSTALLER_TOKEN, id="installer")]

VALID = [
    pytest.param("192.168.3.10", ["192.168.3.10"], id="single-ip"),
    pytest.param("192.168.3.0/24", ["192.168.3.0/24"], id="single-cidr"),
    pytest.param("192.168.3.0/24,10.8.0.0/16", ["192.168.3.0/24", "10.8.0.0/16"], id="comma-string"),
    pytest.param("192.168.3.0/24,10.8.0.5", ["192.168.3.0/24", "10.8.0.5"], id="comma-string-cidr-and-ip"),
    pytest.param(["192.168.3.0/24"], ["192.168.3.0/24"], id="array-one"),
    pytest.param(["192.168.3.0/24", "10.8.0.5"], ["192.168.3.0/24", "10.8.0.5"], id="array-two"),
    pytest.param("203.0.113.0/24", ["203.0.113.0/24"], id="public-not-restricted"),
    pytest.param("10.20.30.40/32", ["10.20.30.40/32"], id="host-slash-32"),
]

INVALID = [
    pytest.param("0.0.0.0/0", id="slash-0"),
    pytest.param("0.0.0.0", id="zero-address"),
    pytest.param("0.0.0.0/32", id="zero-address-slash-32"),
    pytest.param("Any", id="Any"),
    pytest.param("any", id="any-lowercase"),
    pytest.param("LocalSubnet", id="LocalSubnet"),
    pytest.param("Internet", id="Internet-keyword"),
    pytest.param("DefaultGateway", id="DefaultGateway-keyword"),
    pytest.param("fe80::/64", id="ipv6-cidr"),
    pytest.param("2001:db8::1", id="ipv6-address"),
    pytest.param("::ffff:192.168.3.1", id="ipv4-mapped-ipv6"),
    pytest.param("", id="empty-string"),
    pytest.param("   ", id="blank-string"),
    pytest.param(",", id="only-comma"),
    pytest.param("192.168.3.0/24,", id="trailing-empty-item"),
    pytest.param(",192.168.3.0/24", id="leading-empty-item"),
    pytest.param("192.168.3.0/24,,10.8.0.0/16", id="middle-empty-item"),
    pytest.param([], id="empty-array"),
    pytest.param(["192.168.3.0/24", ""], id="array-empty-item"),
    pytest.param(["192.168.3.0/24", 10], id="array-non-string-item"),
    pytest.param(["192.168.3.0/24", None], id="array-null-item"),
    pytest.param(["192.168.3.0/24", "0.0.0.0"], id="array-with-zero-address"),
    pytest.param(["192.168.3.0/24", "0.0.0.0/0"], id="array-with-slash-0"),
    pytest.param(["192.168.3.0/24", "LocalSubnet"], id="array-with-keyword"),
    pytest.param(["192.168.3.0/24", "fe80::/64"], id="array-with-ipv6"),
    pytest.param("192.168.3.0/24,0.0.0.0", id="comma-with-zero-address"),
    pytest.param("192.168.3.0/24,Any", id="comma-with-Any"),
    pytest.param("192.168.3.0/24,fe80::/64", id="comma-with-ipv6"),
    pytest.param(["192.168.3.0/24", "10.0.0.0/8'; Write-Output PWNED; '"], id="array-with-injection"),
]


def _assert_bad_lan_remote(r) -> None:
    assert r.status_code == 400, f"期望 400,实际 {r.status_code} {r.text[:300]}"
    body = r.json()
    assert body["ok"] is False and body["code"] == "INVALID_ARGS"
    assert body["error"]["reason"] == BAD_REASON


# ---------------------------------------------------------------- 合法形式
@pytest.mark.parametrize("role", ["elevated-console", "installer"])
@pytest.mark.parametrize("lan_remote,items", VALID)
async def test_valid_lan_remote_forms_create_lan_rule(rig, role, lan_remote, items):
    await rig.deps.netprobe.refresh()
    token = await elevated_console_token(rig) if role == "elevated-console" else INSTALLER_TOKEN
    async with client(rig, token=token) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": lan_remote})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["lan"]["result"] == "created" and b["lan"]["rule_name"] == LAN_RULE
    rule = rig.firewall.rules[LAN_RULE]
    assert rule.local_port == 17600
    for item in items:
        assert item in str(rule.remote_address), f"{item} 未进入 LAN 规则的 RemoteAddress:{rule.remote_address!r}"


# ---------------------------------------------------------------- 非法形式
@pytest.mark.parametrize("token", ROLES)
@pytest.mark.parametrize("lan_remote", INVALID)
async def test_invalid_lan_remote_forms_are_400_and_build_nothing(rig, token, lan_remote):
    await rig.deps.netprobe.refresh()
    async with client(rig, token=token) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": lan_remote})
    _assert_bad_lan_remote(r)
    assert rig.firewall.calls == [], f"非法 lan_remote 仍调用了防火墙后端:{rig.firewall.calls}"
    assert rig.firewall.rules == {}


# ---------------------------------------------------------------- lan 开关组合
@pytest.mark.parametrize("token", ROLES)
@pytest.mark.parametrize("body", [
    pytest.param({"lan": True}, id="lan-true-missing"),
    pytest.param({"lan": True, "lan_remote": None}, id="lan-true-null"),
])
async def test_lan_true_without_lan_remote_is_400_and_builds_nothing(rig, token, body):
    """裁决 2:不再回落 ``wsl_subnet_fallback``;17610 那条也不先建。"""
    await rig.deps.netprobe.refresh()
    async with client(rig, token=token) as c:
        r = await c.post("/wa/v1/firewall/ensure", json=body)
    _assert_bad_lan_remote(r)
    assert rig.firewall.calls == [] and rig.firewall.rules == {}


@pytest.mark.parametrize("token", ROLES)
@pytest.mark.parametrize("lan_remote", [
    pytest.param("10.0.0.0/8'; Write-Output PWNED; '", id="injection"),
    pytest.param("0.0.0.0/0", id="slash-0"),
    pytest.param("0.0.0.0", id="zero-address"),
    pytest.param("LocalSubnet", id="keyword"),
    pytest.param("fe80::/64", id="ipv6"),
    pytest.param("", id="empty"),
    pytest.param(17600, id="non-string"),
])
async def test_lan_false_with_invalid_lan_remote_is_400_and_builds_nothing(rig, token, lan_remote):
    """裁决 2:``lan:false`` 带值也校验。"""
    await rig.deps.netprobe.refresh()
    async with client(rig, token=token) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": False, "lan_remote": lan_remote})
    _assert_bad_lan_remote(r)
    assert rig.firewall.calls == [] and rig.firewall.rules == {}


# ---------------------------------------------------------------- 多地址的脚本形状(真 WinFirewall 脚本生成,进程调用只捕获)
def _ordered_tokens(script: str) -> list[tuple[str, str]]:
    """按 PowerShell 单引号规则切成有序的 ``('code'|'lit', text)``;只用于对已判安全的脚本取形状。"""
    out: list[tuple[str, str]] = []
    i, n, code = 0, len(script), []
    while i < n:
        ch = script[i]
        if ch in SQ:
            if code:
                out.append(("code", "".join(code)))
                code = []
            j, buf = i + 1, []
            while j < n:
                if script[j] in SQ:
                    if j + 1 < n and script[j + 1] in SQ:
                        buf.append(script[j + 1])
                        j += 2
                        continue
                    break
                buf.append(script[j])
                j += 1
            out.append(("lit", "".join(buf)))
            i = j + 1
            continue
        code.append(ch)
        i += 1
    if code:
        out.append(("code", "".join(code)))
    return out


def _remote_address_list(script: str) -> Optional[list[str]]:
    toks = _ordered_tokens(script)
    for k, (kind, text) in enumerate(toks):
        if kind == "code" and re.search(r"-RemoteAddress\s+$", text, re.IGNORECASE):
            items: list[str] = []
            m = k + 1
            while m < len(toks) and toks[m][0] == "lit":
                items.append(toks[m][1])
                if m + 1 < len(toks) and re.fullmatch(r"\s*,\s*", toks[m + 1][1]) and toks[m + 1][0] == "code":
                    m += 2
                    continue
                break
            return items
    return None


def _lan_rule_create_calls(rec) -> list:
    hits = []
    for call in rec.calls:
        scripts, data = channels(call)
        text = " ".join(scripts + data)
        if LAN_RULE in text and re.search(r"New-NetFirewallRule", " ".join(scripts)):
            hits.append(call)
    return hits


@pytest.mark.parametrize("lan_remote,items", [
    pytest.param("192.168.3.0/24,10.8.0.5", ["192.168.3.0/24", "10.8.0.5"], id="comma-string"),
    pytest.param(["192.168.3.0/24", "10.8.0.0/16", "172.30.1.7"], ["192.168.3.0/24", "10.8.0.0/16", "172.30.1.7"],
                 id="array-three"),
    pytest.param("192.168.3.0/24", ["192.168.3.0/24"], id="single"),
])
async def test_multi_address_reaches_remote_address_as_literal_list(rig, recorder, lan_remote, items):
    await rig.deps.netprobe.refresh()
    rig.deps.netprobe._fw = WinFirewall()                   # noqa: SLF001 —— 真脚本生成器;进程调用已被 recorder 捕获
    async with client(rig, token=await elevated_console_token(rig)) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": lan_remote})
    assert r.status_code == 200, r.text
    calls = _lan_rule_create_calls(recorder)
    assert calls, "没有捕获到建 LAN 规则的 PowerShell 调用"
    for item in items:
        assert_only_literal(calls, item, raised=None)
    for call in calls:
        scripts, _data = channels(call)
        shapes = [s for s in (_remote_address_list(x) for x in scripts) if s is not None]
        if shapes:
            assert shapes[0] == items, f"-RemoteAddress 不是逐项字面量列表:{shapes[0]!r}\n{scripts}"
        else:                                                # 参数化实现:地址经 stdin JSON 以数组送达
            assert call.stdin is not None and any(
                isinstance(v, list) and v == items for v in _json_values(call.stdin)), call


def _json_values(text: str) -> list:
    try:
        obj = json.loads(text)
    except ValueError:
        return []
    out: list = []

    def walk(o):                                             # noqa: ANN001
        out.append(o)
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out
