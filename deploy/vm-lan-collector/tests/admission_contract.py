"""A synthetic device behind the real institution transport, receiver ledger, Bus and receipt publisher."""
import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
from uuid import uuid4

from qtrade_agent.adapters.qidian.ui_controls import SendOutcome
from qtrade_agent.models import Message, Session
from relay.gateway_paths import account_paths
from relay.protocol import Codec, envelope


class CoordinationProbe:
    def __init__(self, root):
        self.requests = 0
        self.receivers = 0
        self.mutex = threading.Lock()
        self.exclusive = None
        if root is None:  # Reproducing the predecessor, which has no UI coordination.
            return
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "idle"))
        from gate import DeviceGate
        root.mkdir(mode=0o700)
        for name in ("device.lock", "foreground.lock", "screen-ready.lock"):
            (root / name).touch(mode=0o600)
        self.gate = DeviceGate(root)

    def foreground_sync(self):
        from station_ui_coordination import StationUiCoordination
        return StationUiCoordination.foreground_sync(self)

    def set_busy(self, busy):
        if busy:
            self.exclusive = self.gate.idle()
            assert self.exclusive.__enter__().acquired
        else:
            self.exclusive.__exit__(None, None, None)
            self.exclusive = None

    def request_prepare(self, min_valid_s=None):
        assert min_valid_s == 40
        self.requests += 1

    async def start(self):
        pass

    async def stop(self):
        pass


async def condition(check, timeout=35):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(.04)


class AdmissionRun:
    def __init__(self, keys, wb, uid, context, client, gate_dir):
        self.binding = keys.binding(wb, uid)
        self.paths = account_paths(wb, uid)
        self.codec = Codec(self.binding)
        self.context = context
        self.client = client
        self.actions = []
        self.uncertain = False
        self.coord = CoordinationProbe(gate_dir)

    def bind(self, agent):
        self.agent = agent
        agent.ui_coordination = self.coord
        async def device_send(account, peer, text):
            assert self.coord.receivers > 0
            with self.coord.gate.idle() as probe:
                assert not probe.acquired
            native_id, stamp = uuid4().hex, time.time()
            self.actions.append(native_id)
            if self.uncertain:
                raise RuntimeError("synthetic device action reply lost")
            observed = Message(account_id=account.id, channel="qidian", session=Session(account.id, peer, "private"),
                               dir="out", type="text", text=text, ts_ms=int(stamp*1000), source="qidian_db",
                               ext_msg_id=native_id, sender_id=account.self_uid, self=True)
            observed._native_account_uid = account.self_uid
            agent.events.ingest_batch([observed])
            return SendOutcome(True, evidence={"action_native_id": native_id, "action_occurred_at": stamp})
        # The fixture supplies the device's action receipt and independent
        # native-row observation. The production Bus must join both.
        agent.qidian_ui.private_commit = device_send
        agent.qidian_ui._send = device_send

    @property
    def host(self):
        return self.agent.xunjia_v22_host.hosts["qd01", self.binding.account_uid]

    def command(self, *, lifetime=80, peer="10003"):
        body = "isolated " + uuid4().hex
        return dict(owner_user_id=self.binding.owner_user_id, account_uid=self.binding.account_uid,
                    workbench_id=self.binding.workbench_id, command_id=uuid4().hex, peer_id=peer,
                    kind="manual_send", op="send_text", text=body, content_hash=hashlib.sha256(body.encode()).hexdigest(),
                    context_id=self.context, account_epoch=0, source_watermark=0, control_version=1,
                    transport="oss", business_version="2.2", expires_at=time.time()+lifetime)

    def packet(self, command, kind="command"):
        mid = uuid4().hex
        data=envelope(self.binding, kind, command, message_id=mid, peer_id=command["peer_id"],
                      command_id=command["command_id"], content_hash=command["content_hash"],
                      control_version=command["control_version"], created_at=time.time(),
                      expires_at=command["expires_at"] if kind=="command" else time.time()+80)
        return mid, self.codec.pack(data)

    async def upload_packet(self, packet):
        mid, wire = packet
        await asyncio.to_thread(self.client(self.paths["downlink_path"]).upload, mid+".bin", wire)
        return mid

    async def upload(self, command, kind="command"):
        return await self.upload_packet(self.packet(command, kind))

    def snapshot_receivers(self, directory):
        directory.mkdir()
        files = [Path(self.host.ledger.path), Path(self.host.bridge.adapters["oss"].store.path)]
        for path in files:
            self.copy_database(path, directory/path.name)
        return files

    @staticmethod
    def copy_database(source, destination):
        with sqlite3.connect(source.as_uri()+"?mode=ro",uri=True) as before, sqlite3.connect(destination) as after:
            before.backup(after)

    def records(self, command):
        ledger = self.host.ledger
        with ledger._db() as db:
            return [tuple(row) for row in db.execute(
                "SELECT status,evidence FROM rx_audit WHERE scope=? AND command_id=? ORDER BY seq",
                (ledger.scope, command["command_id"]))]

    def acked(self, mid):
        transport = self.host.bridge.adapters["oss"]
        with transport.store.db() as db:
            row=db.execute("SELECT acked FROM tx_message WHERE scope=? AND id=?", (transport.store.scope,mid)).fetchone()
        return None if row is None else row[0]

    def original_source(self, mid, command):
        transport = self.host.bridge.adapters["oss"]
        with transport.store.db() as db:
            data = json.loads(db.execute("SELECT data FROM tx_message WHERE scope=? AND id=?",
                                         (transport.store.scope,mid)).fetchone()[0])
        assert data["payload"] == command and data["expires_at"] == command["expires_at"]

    async def receipt(self, command, status):
        stream = self.client(self.paths["uplink_path"])
        async with asyncio.timeout(50):
            while True:
                item = await asyncio.to_thread(stream.download)
                if item:
                    env = self.codec.unpack(item.content)
                    if env["kind"]=="receipt" and env["command_id"]==command["command_id"]:
                        assert env["payload"]["status"] == status, (status,env["payload"]["status"],env["payload"]["evidence"])
                        return env["payload"]
                await asyncio.sleep(.07)

    async def before_claim(self, power, *, baseline=False):
        cmd = self.command()
        bridge = self.host.bridge
        poll = bridge._oss_inputs
        cut = threading.Event()
        def lose_after_download(limit, errors):
            inputs = poll(limit, errors)
            if inputs and any(env.get("command_id")==cmd["command_id"] for env,*_ in inputs) and not cut.is_set():
                cut.set()
                asyncio.run_coroutine_threadsafe(power(False), self.host.loop).result(timeout=5)
            return inputs
        bridge._oss_inputs = lose_after_download
        try:
            mid = await self.upload(cmd)
            if baseline:
                result=await self.receipt(cmd,"failed")
                await condition(lambda:self.acked(mid)==1)
                assert cut.is_set() and result["evidence"]=="collector-account-offline"
                assert self.records(cmd)==[("pending","native-execution-claimed"),("failed","collector-account-offline")]
                assert not self.actions and not self.agent.store.qidian_claims("qd01",cmd["command_id"])
                return cmd,mid
            await condition(lambda: cut.is_set() and self.coord.requests > 0)
            assert self.acked(mid)==0 and not self.records(cmd)
            self.original_source(mid, cmd)
            assert not self.actions and not self.agent.store.qidian_claims("qd01",cmd["command_id"])
        finally:
            bridge._oss_inputs = poll
        return cmd,mid

    async def after_claim(self, power):
        cmd = self.command(peer="10005")
        host = self.host
        online = host.online_guard
        cut = threading.Event()
        committed_checks = 0
        def lose_after_commit():
            nonlocal committed_checks
            if not cut.is_set() and ("pending","native-execution-claimed") in self.records(cmd):
                committed_checks += 1
                if committed_checks == 2:
                    # Let the outer send callback see a valid lease. Force
                    # the frozen host's own next check to report the loss.
                    cut.set()
            return not cut.is_set() and online()
        host.online_guard=lose_after_commit
        try:
            mid=await self.upload(cmd)
            await condition(lambda: ("held","station-native-identity-before-dispatch") in self.records(cmd))
            assert self.records(cmd)==[("pending","native-execution-claimed"),("held","station-native-identity-before-dispatch")]
            assert self.acked(mid)==0 and not self.agent.store.qidian_claims("qd01",cmd["command_id"])
            self.original_source(mid, cmd)
            assert not self.actions
            assert committed_checks == 2
            await power(False)
            query = await self.upload(cmd, "query")
            waiting = await self.receipt(cmd, "pending")
            assert waiting["evidence"] == "station-native-identity-before-dispatch"
            await condition(lambda: self.acked(query) == 1)
            assert self.acked(mid) == 0 and not self.actions
        finally:
            host.online_guard=online
        return cmd,mid
