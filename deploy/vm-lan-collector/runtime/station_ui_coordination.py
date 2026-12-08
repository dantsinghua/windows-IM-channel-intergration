"""Coordinate foreground UI mutex between the web screen and Bus sends (no idle UI worker)."""
import asyncio
from contextlib import contextmanager
from pathlib import Path
import threading

SLOT = "qd01"
ROOT = Path("/run/qtrade-vmlan-ui")


class StationUiCoordination:
    def __init__(self, agent, settings):
        from gate import DeviceGate
        self.agent = agent
        self.gate = DeviceGate(settings["ui_gate_dir"])
        self.receivers = 0
        self.mutex = threading.Lock()
        self.tails = set()
        original = agent.bus.submit

        async def submit(cmd):
            if cmd.account_id != SLOT:
                return await original(cmd)
            guard = self.gate.foreground()
            await guard.__aenter__()
            try:
                return await original(cmd)
            finally:
                if agent.bus.account_quiescent(SLOT):
                    await guard.__aexit__(None, None, None)
                else:
                    tail = asyncio.create_task(self._drain(guard))
                    self.tails.add(tail)
                    tail.add_done_callback(self.tails.discard)

        agent.bus.submit = submit

    async def _drain(self, guard):
        try:
            while not self.agent.bus.account_quiescent(SLOT):
                await asyncio.sleep(0.05)
        finally:
            await guard.__aexit__(None, None, None)

    @contextmanager
    def foreground_sync(self):
        with self.gate.try_foreground() as acquired:
            if acquired:
                with self.mutex:
                    self.receivers += 1
            try:
                yield acquired
            finally:
                if acquired:
                    with self.mutex:
                        self.receivers -= 1

    def request_prepare(self, min_valid_s=None):
        self.agent._next_identity_check = 0
        host = getattr(self.agent, "xunjia_v22_host", None)
        if host is not None:
            host._presence_wake.set()

    async def start(self):
        return None

    async def stop(self):
        if self.tails:
            await asyncio.gather(*tuple(self.tails), return_exceptions=True)


def setup_station_ui(agent, settings):
    root = settings.get("ui_gate_dir")
    if root is not None and Path(root) != ROOT:
        raise ValueError("unexpected station UI gate directory")
    agent.ui_coordination = StationUiCoordination(agent, settings) if root else None
    return agent.ui_coordination
