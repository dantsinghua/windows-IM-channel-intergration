"""Actual producer contract with fake OS and in-memory NetProbe dependencies."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "winagent" / "src"))

from qtrade_winagent.alerts import AlertBuffer
from qtrade_winagent.config import AlertConfig, NetConfig, ProbeConfig
from qtrade_winagent.db import Db
from qtrade_winagent.fakes import FakeFirewall, FakeNet, FakeProbe
from qtrade_winagent.netprobe import NetProbe
from qtrade_winagent.win import firewall as producer

RULE_NAME = "QTrade-WinAgent-17610-from-WSL"
_PS_SINGLE_QUOTES = "'\u2018\u2019\u201a\u201b"
_PS_STOP = ";|}"


def _ps_element(text: str, i: int) -> tuple[str, int]:
    if text[i] in _PS_SINGLE_QUOTES:
        out, i = [], i + 1
        while i < len(text):
            if text[i] in _PS_SINGLE_QUOTES:
                if i + 1 < len(text) and text[i + 1] in _PS_SINGLE_QUOTES:
                    out.append(text[i + 1])
                    i += 2
                    continue
                return "".join(out), i + 1
            out.append(text[i])
            i += 1
        raise AssertionError(f"Unterminated PowerShell literal: {text!r}")
    start = i
    while i < len(text) and not text[i].isspace() and text[i] not in "," + _PS_STOP:
        i += 1
    return text[start:i], i


def ps_params(script: str, command: str = "NetFirewallRule") -> dict[str, object]:
    """Bind ``-Name value`` pairs of the first ``*-<command>`` invocation; names are case-insensitive."""
    head = script.find("-" + command)
    assert head > 0, f"No {command} invocation in: {script!r}"
    i, params = script.index(" ", head), {}
    while i < len(script):
        while i < len(script) and script[i].isspace():
            i += 1
        if i >= len(script) or script[i] in _PS_STOP:
            break
        assert script[i] == "-", f"Positional argument at {i} in: {script!r}"
        j = i + 1
        while j < len(script) and (script[j].isalnum() or script[j] == "_"):
            j += 1
        name, i = script[i + 1:j].lower(), j + (script[j:j + 1] == ":")
        assert name and name not in params, f"Empty or duplicate -{name} in: {script!r}"
        while i < len(script) and script[i] == " ":
            i += 1
        if i >= len(script) or script[i] == "-" or script[i] in _PS_STOP:
            params[name] = True
            continue
        values = []
        while True:
            value, i = _ps_element(script, i)
            values.append(value)
            k = i
            while k < len(script) and script[k] == " ":
                k += 1
            if k < len(script) and script[k] == ",":
                i = k + 1
                while i < len(script) and script[i] == " ":
                    i += 1
                continue
            break
        params[name] = values[0] if len(values) == 1 else tuple(values)
    return params


@pytest.mark.parametrize("script,expected", [
    ("New-NetFirewallRule -DisplayName 'a b' -Profile Any -LocalPort 17610",
     {"displayname": "a b", "profile": "Any", "localport": "17610"}),
    ("Set-NetFirewallRule -DisplayName 'it''s' -RemoteAddress '10.0.0.0/8','172.16.0.0/12' -Program:'C:\\x y\\a.exe'",
     {"displayname": "it's", "remoteaddress": ("10.0.0.0/8", "172.16.0.0/12"), "program": "C:\\x y\\a.exe"}),
    ("$r=Get-NetFirewallRule -DisplayName '-Name ''; x' -ErrorAction SilentlyContinue; if($r){-Name 'no'}",
     {"displayname": "-Name '; x", "erroraction": "SilentlyContinue"}),
    ("Get-NetFirewallRule -DisplayName 'n' -PolicyStore ActiveStore | Select-Object -First 1",
     {"displayname": "n", "policystore": "ActiveStore"}),
])
def test_ps_params_binds_values_by_powershell_single_quote_rules(script, expected):
    assert ps_params(script) == expected


def make_probe(mode: str):
    clock = lambda: 1_700_000_000_000
    db = Db(":memory:", clock=clock).open()
    net = FakeNet()
    if mode == "mirrored":
        net.set_wsl_ipv4(None)

    async def guest():
        return {"networking_mode": mode, "guest_ip": "127.0.0.1" if mode == "mirrored" else "172.23.16.2"}

    probe = NetProbe(db, net, FakeFirewall(), FakeProbe(), NetConfig(), ProbeConfig(),
                     AlertBuffer(AlertConfig(), clock=clock),
                     svc_exe=r"C:\fixture\qtrade-winagent-svc.exe", clock=clock, guest_ip_provider=guest)
    return db, probe


@pytest.mark.parametrize("mode,remote", [("nat", "172.23.16.0/20"), ("mirrored", "172.16.0.0/12")])
def test_actual_netprobe_selects_current_nat_or_documented_mirrored_fallback(mode, remote):
    db, probe = make_probe(mode)
    try:
        asyncio.run(probe.refresh())
        spec = probe._rule_spec()
        assert spec.remote_address == remote
        assert spec.interface_alias == "vEthernet (WSL)"
        assert spec.program == r"C:\fixture\qtrade-winagent-svc.exe"
        assert (spec.profile, spec.protocol, spec.local_port) == ("Any", "TCP", 17610)
        if mode == "mirrored":
            assert probe.state.host_ip == "127.0.0.1"
            assert probe.state.wsl_subnet is None
    finally:
        db.close()


def test_actual_win_firewall_creates_display_name_without_forcing_internal_name(monkeypatch):
    db, probe = make_probe("nat")
    calls = []

    def fake_ps(script, timeout=20):
        calls.append(script)
        if script.startswith("$r=Get-NetFirewallRule"):
            return 0, "", ""
        if script.startswith("New-NetFirewallRule"):
            return 0, "", ""
        if script.startswith("Get-NetFirewallRule") and ps_params(script).get("policystore") == "ActiveStore":
            return 0, RULE_NAME, ""
        raise AssertionError(f"Unexpected OS command: {script}")

    monkeypatch.setattr(producer, "require_windows", lambda operation: None)
    monkeypatch.setattr(producer, "_ps", fake_ps)
    try:
        asyncio.run(probe.refresh())
        assert producer.WinFirewall().put_rule(probe._rule_spec()) == "created"
        create = ps_params(next(c for c in calls if c.startswith("New-NetFirewallRule")))
        assert create["displayname"] == RULE_NAME
        assert "name" not in create
        assert create["program"] == r"C:\fixture\qtrade-winagent-svc.exe"
        assert create["profile"] == "Any"
        assert all(ps_params(c).get("displayname") == RULE_NAME for c in calls)
    finally:
        db.close()
