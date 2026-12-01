"""Keep the network and power monitoring cadence bounded with no host calls."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from qtrade_winagent import main_svc
from qtrade_winagent.backends import Adapter
from qtrade_winagent.win import netinfo


def test_windows_network_consumers_share_one_process_sample_per_cycle(monkeypatch):
    now = 100.0
    ip = "172.20.16.1"
    name = "vEthernet (WSL)"

    def captured_process(_args, *, timeout):
        return SimpleNamespace(stdout=json.dumps({
            "adapters": [{"Name": name, "InterfaceDescription": netinfo.WSL_DESC,
                          "Status": "Up", "ifIndex": 30}],
            "ips": [{"ifIndex": 30, "IPAddress": ip, "PrefixLength": 20}],
            "mtus": [{"ifIndex": 30, "NlMtu": 1500}],
            "routes": [{"ifIndex": 30, "DestinationPrefix": "0.0.0.0/0"}],
        }))

    process = Mock(side_effect=captured_process)
    monkeypatch.setattr(netinfo, "require_windows", lambda _name: None)
    monkeypatch.setattr(netinfo, "run_text", process)
    monkeypatch.setattr(netinfo, "time", SimpleNamespace(monotonic=lambda: now))
    net = netinfo.WinNet()

    assert net.wsl_adapter().ipv4 == ip
    assert net.adapters()[0].mtu == 1500
    assert net.has_default_route()
    assert process.call_count == 1

    now += 10
    ip = "172.21.16.1"
    assert net.wsl_adapter().ipv4 == ip
    assert process.call_count == 2


async def test_host_hint_refreshes_on_address_holder_or_lease_change(monkeypatch):
    now = 100.0
    address = "172.20.16.1"
    monkeypatch.setattr(main_svc, "time", SimpleNamespace(monotonic=lambda: now))

    def read_adapter():
        return Adapter(name="vEthernet (WSL)", description=netinfo.WSL_DESC,
                       up=True, ipv4=address, prefix_length=20)

    hub = SimpleNamespace(user_agent_online=True, holder=object(),
                          call=AsyncMock(return_value={"written": True}))
    state = SimpleNamespace(host_ip=None)
    probe = SimpleNamespace(
        _net=SimpleNamespace(wsl_adapter=read_adapter),
        state=state,
        host_json=lambda: {"host_ip": state.host_ip, "written_ms": int(now * 1000)},
        agent_endpoint=AsyncMock(return_value=None),
        _networking_mode=None,
    )
    deps = SimpleNamespace(hub=hub, netprobe=probe)

    lease = await main_svc.sync_host_hint(deps)
    hub.call.assert_awaited_once()
    probe.agent_endpoint.assert_awaited_once()
    now += 10
    lease = await main_svc.sync_host_hint(deps, lease)
    assert hub.call.await_count == 1
    assert probe.agent_endpoint.await_count == 1

    address = "172.21.16.1"
    lease = await main_svc.sync_host_hint(deps, lease)
    assert hub.call.await_count == 2
    assert hub.call.call_args.args[1]["host_ip"] == address
    assert probe.agent_endpoint.await_count == 2
    hub.holder = object()
    lease = await main_svc.sync_host_hint(deps, lease)
    assert hub.call.await_count == 3
    assert probe.agent_endpoint.await_count == 3

    now += 59.9
    lease = await main_svc.sync_host_hint(deps, lease)
    assert hub.call.await_count == 3
    now += 0.1
    lease = await main_svc.sync_host_hint(deps, lease)
    assert hub.call.await_count == 4
    assert probe.agent_endpoint.await_count == 3

    hub.user_agent_online = False
    assert await main_svc.sync_host_hint(deps, lease) is None
    assert hub.call.await_count == 4
    hub.user_agent_online = True
    await main_svc.sync_host_hint(deps)
    assert hub.call.await_count == 5
    assert probe.agent_endpoint.await_count == 4


async def test_periodic_power_recheck_uses_ten_minute_cadence(monkeypatch):
    elapsed = 0.0
    moments = iter((10.0, 50.0, 599.9, 600.0, 610.0))

    class CycleClock:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def sleep(self, seconds):
            nonlocal elapsed
            assert seconds == 10
            elapsed = next(moments, None)
            if elapsed is None:
                raise asyncio.CancelledError

    monkeypatch.setattr(main_svc, "asyncio", CycleClock())
    monkeypatch.setattr(main_svc, "time", SimpleNamespace(time=lambda: 1_790_000_000.0 + elapsed))
    power_checks = []
    monitor = SimpleNamespace(**{name: Mock() for name in (
        "sample_fast", "check_session_locked", "sample_slow", "check_disks", "check_pending_reboot",
        "aggregate",
    )})
    deps = SimpleNamespace(
        cfg=SimpleNamespace(monitor=SimpleNamespace(sample_interval_s=10, slow_interval_s=60)),
        monitor=monitor,
        netprobe=SimpleNamespace(desired_listen=lambda: ["127.0.0.1"], refresh=AsyncMock()),
        listen=["127.0.0.1"],
        hub=SimpleNamespace(user_agent_online=False),
        power=SimpleNamespace(recheck=lambda: power_checks.append(elapsed)),
    )

    with pytest.raises(asyncio.CancelledError):
        await main_svc.periodic(deps)

    assert power_checks == [0.0, 600.0]
    assert monitor.check_session_locked.call_count == 6
