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
        if script.startswith("Get-NetFirewallRule") and "-PolicyStore ActiveStore" in script:
            return 0, "QTrade-WinAgent-17610-from-WSL", ""
        raise AssertionError(f"Unexpected OS command: {script}")

    monkeypatch.setattr(producer, "require_windows", lambda operation: None)
    monkeypatch.setattr(producer, "_ps", fake_ps)
    try:
        asyncio.run(probe.refresh())
        assert producer.WinFirewall().put_rule(probe._rule_spec()) == "created"
        create = next(c for c in calls if c.startswith("New-NetFirewallRule"))
        assert "-DisplayName 'QTrade-WinAgent-17610-from-WSL'" in create
        assert " -Name " not in create
        assert r"-Program 'C:\fixture\qtrade-winagent-svc.exe'" in create
        assert "-Profile Any" in create
        assert all("-DisplayName" in c for c in calls)
    finally:
        db.close()
