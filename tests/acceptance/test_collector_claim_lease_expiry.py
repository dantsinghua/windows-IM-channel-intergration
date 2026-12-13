"""Independent acceptance tests for institutional account-claim lease liveness and auto-expiry.

Spec references:
  - User requirement: silent/dead consumer seats without polling heartbeats or reception traces
    must be automatically released so another consumer can claim and resume consumption.
  - Formal specification: docs/02-后端与本地数据库设计.md#qidian-relay-claim (R6-123, 2026-12-08).

All fixtures, account UIDs, workbench IDs, peer IDs and message texts in this file are 100% synthetic.
"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import sqlite3
from types import SimpleNamespace
import uuid

import pytest

from relay.file_gateway import DownloadedFile, FileGatewayError, GatewayAuth
from relay.gateway_paths import (
    CONTRACT,
    DIRECTORY_PATH,
    HEARTBEAT_SECONDS,
    HISTORY_SECONDS,
    OFFLINE_SECONDS,
    InstitutionKeys,
    account_paths,
)
from relay.institution_codec import InstitutionCodec
from relay.protocol import Binding, Codec, digest, envelope, session_reset_hash, wechat_peer
from server.institution_transport import InstitutionTransport

from qtrade_agent.ossbox.claim_wire import claim_reply_path
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from qtrade_agent.ossbox.institution_snapshots import SnapshotPublisher
from qtrade_agent.store import Store


SYNTH_WORKBENCH_ID = "wb_synth_lease_01"
SYNTH_WORKBENCH_NAME = "Synth Lease Workbench"
SYNTH_AUTH = GatewayAuth("synth-lease-gateway-key-01", b"0123456789abcdef")
SYNTH_KEYS = InstitutionKeys.from_auth(SYNTH_AUTH)


class ManualClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self._now = float(initial)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        assert seconds >= 0
        self._now += float(seconds)
        return self._now

    def set(self, timestamp: float) -> float:
        self._now = float(timestamp)
        return self._now


class _MemoryQueueClient:
    def __init__(self, gateway: "_MemoryFileGateway", path: str) -> None:
        self._gateway = gateway
        self.path = path
        self.queue_identity = f"memory://synth-file-gateway/{path}"

    def _check_online(self, *, is_downlink_read: bool = False) -> None:
        if is_downlink_read and self.path in self._gateway.downlink_offline_paths:
            raise FileGatewayError("FILE_GATEWAY_UNAVAILABLE", status=503, ambiguous=False)
        if is_downlink_read and self._gateway.all_downlinks_offline and self.path.startswith("xd"):
            raise FileGatewayError("FILE_GATEWAY_UNAVAILABLE", status=503, ambiguous=False)

    def pending(self) -> int:
        self._check_online(is_downlink_read=True)
        return len(self._gateway.queues[self.path])

    def upload(self, name: str, data: bytes) -> dict[str, str]:
        file_key = str(uuid.uuid4())
        item = (name, bytes(data), file_key)
        self._gateway.queues[self.path].append(item)
        self._gateway.history[self.path].append(item)
        return {"file_key": file_key, "file_name": name}

    def download(self) -> DownloadedFile | None:
        self._check_online(is_downlink_read=True)
        queue = self._gateway.queues[self.path]
        if not queue:
            return None
        name, data, _ = queue.popleft()
        return DownloadedFile(name=name, content=data)


class _MemoryFileGateway:
    def __init__(self) -> None:
        self.queues: dict[str, deque[tuple[str, bytes, str]]] = {}
        self.history: dict[str, list[tuple[str, bytes, str]]] = {}
        self.all_downlinks_offline = False
        self.downlink_offline_paths: set[str] = set()

    def client(self, path: str) -> _MemoryQueueClient:
        self.queues.setdefault(path, deque())
        self.history.setdefault(path, [])
        return _MemoryQueueClient(self, path)


class _SyntheticSettings:
    def __init__(self, workbench_id: str = SYNTH_WORKBENCH_ID, workbench_name: str = SYNTH_WORKBENCH_NAME) -> None:
        self.workbench_id = workbench_id
        self._workbench_name = workbench_name
        self.state = "stopped"
        self.applied_revision = None
        self._revision = "a" * 32

    def saved(self) -> dict[str, str]:
        return {
            "revision": self._revision,
            "workbench_id": self.workbench_id,
            "workbench_name": self._workbench_name,
            "base_url": "https://synth-gateway.invalid",
        }

    def view(self) -> dict[str, object]:
        return {
            "workbench_id": self.workbench_id,
            "workbench_name": self._workbench_name,
            "base_url": "https://synth-gateway.invalid",
            "saved": True,
            "configured": True,
        }


class _SyntheticBus:
    supports_xunjia_v22_guard = True

    def __init__(self) -> None:
        self.adapters: dict[str, object] = {}
        self.events = SimpleNamespace(emit=lambda *args, **kwargs: None)

    def account_quiescent(self, account_id: str) -> bool:
        return True


class _SyntheticConsumer:
    """Simulated external consumer using real protocol codecs and service transport."""

    def __init__(
        self,
        *,
        consumer_id: str,
        holder_id: str,
        owner_user_id: str,
        gateway: _MemoryFileGateway,
        clock: ManualClock,
        work_dir,
        workbench_id: str = SYNTH_WORKBENCH_ID,
        keys: InstitutionKeys = SYNTH_KEYS,
    ) -> None:
        self.consumer_id = consumer_id
        self.holder_id = holder_id
        self.owner_user_id = owner_user_id
        self.gateway = gateway
        self.clock = clock
        self.work_dir = work_dir
        self.workbench_id = workbench_id
        self.keys = keys
        self._transports: dict[tuple[str, str], InstitutionTransport] = {}

    def service_binding(self, uid: str, *, channel: str = "qidian") -> Binding:
        return Binding(
            self.owner_user_id,
            uid,
            self.workbench_id,
            self.keys.seal_key,
            self.keys.sign_key,
            channel=channel,
        )

    def wire_codec(self, uid: str, *, channel: str = "qidian") -> Codec:
        collector_binding = self.keys.binding(self.workbench_id, uid, channel=channel)
        return Codec(collector_binding, clock=self.clock)

    def service_codec(self, uid: str, *, channel: str = "qidian") -> InstitutionCodec:
        return InstitutionCodec(self.service_binding(uid, channel=channel), self.keys.owner_id, clock=self.clock)

    def transport(self, uid: str, *, channel: str = "qidian") -> InstitutionTransport:
        key = (channel, uid)
        if key not in self._transports:
            paths = account_paths(self.workbench_id, uid, channel=channel)
            db_path = self.work_dir / f"service-{self.consumer_id}-{channel}-{uid}.sqlite3"
            self._transports[key] = InstitutionTransport(
                self.service_binding(uid, channel=channel),
                self.gateway.client(paths["uplink_path"]),
                self.gateway.client(paths["downlink_path"]),
                db_path,
                role="service",
                institution_owner=self.keys.owner_id,
                clock=self.clock,
            )
        return self._transports[key]

    def upload_manifest(self, uid: str, payload: dict, *, channel: str = "qidian", message_id: str | None = None) -> str:
        now = self.clock()
        mid = message_id or f"synth-manifest-{uuid.uuid4().hex}"
        body = {"contract": CONTRACT, **payload}
        env = envelope(
            self.service_binding(uid, channel=channel),
            "manifest",
            body,
            message_id=mid,
            created_at=now,
            expires_at=now + HISTORY_SECONDS,
        )
        blob = self.service_codec(uid, channel=channel).pack(env)
        downlink = account_paths(self.workbench_id, uid, channel=channel)["downlink_path"]
        self.gateway.client(downlink).upload(f"{mid}.bin", blob)
        return mid

    def send_sync_claims(self, target_uid: str, *, channel: str = "qidian", request_id: str | None = None) -> str:
        req_id = request_id or f"req-sync-{uuid.uuid4().hex[:12]}"
        self.upload_manifest(
            target_uid,
            {
                "op": "sync_account_claims",
                "request_id": req_id,
                "consumer_id": self.consumer_id,
                "holder_id": self.holder_id,
            },
            channel=channel,
        )
        return req_id

    def send_claim_account(
        self,
        uid: str,
        *,
        expected_generation: int,
        context_id: str,
        context_version: int | None = None,
        renewal_challenge: str | None = None,
        channel: str = "qidian",
        request_id: str | None = None,
    ) -> dict[str, object]:
        req_id = request_id or f"req-claim-{uuid.uuid4().hex[:12]}"
        ver = int(self.clock() * 1_000_000) if context_version is None else context_version
        challenge = renewal_challenge or uuid.uuid4().hex
        payload = {
            "op": "claim_account",
            "request_id": req_id,
            "consumer_id": self.consumer_id,
            "holder_id": self.holder_id,
            "expected_generation": expected_generation,
            "context_id": context_id,
            "context_version": ver,
            "renewal_challenge": challenge,
        }
        self.upload_manifest(uid, payload, channel=channel)
        return payload

    def drain_claim_replies(self, uid: str, *, channel: str = "qidian") -> list[dict]:
        reply_route = claim_reply_path(
            self.keys.institution_id,
            self.workbench_id,
            channel,
            uid,
            self.consumer_id,
        )
        client = self.gateway.client(reply_route)
        codec = self.wire_codec(uid, channel=channel)
        out = []
        while True:
            item = client.download()
            if item is None:
                break
            out.append(codec.unpack(item.content))
        return out

    def upload_command(
        self,
        uid: str,
        *,
        context_id: str,
        peer_id: str = "9000101",
        text: str = "SYNTH_QUOTE_PING_01",
        command_id: str | None = None,
        control_version: int = 1,
        account_epoch: int = 0,
        source_watermark: int = 0,
        ttl: float = 60.0,
        channel: str = "qidian",
    ) -> str:
        now = self.clock()
        cid = command_id or f"cmd-{uuid.uuid4().hex[:16]}"
        expires_at = now + ttl
        content_hash = digest({"command_id": cid, "peer_id": peer_id, "text": text})
        binding = self.service_binding(uid, channel=channel)
        payload = {
            "owner_user_id": binding.owner_user_id,
            "workbench_id": self.workbench_id,
            "account_uid": uid,
            "kind": "send_text",
            "op": "send_text",
            "context_id": context_id,
            "command_id": cid,
            "peer_id": peer_id,
            "text": text,
            "content_hash": content_hash,
            "control_version": control_version,
            "expires_at": expires_at,
            "transport": "oss",
            "account_epoch": account_epoch,
            "business_version": "2.2",
            "source_watermark": source_watermark,
        }
        if channel != "qidian":
            payload["channel"] = channel
        env = envelope(
            binding,
            "command",
            payload,
            message_id=f"msg-{cid}",
            peer_id=peer_id,
            command_id=cid,
            content_hash=content_hash,
            control_version=control_version,
            created_at=now,
            expires_at=expires_at,
        )
        blob = self.service_codec(uid, channel=channel).pack(env)
        downlink = account_paths(self.workbench_id, uid, channel=channel)["downlink_path"]
        self.gateway.client(downlink).upload(f"cmd-{cid}.bin", blob)
        return cid

    def drain_uplink_raw(self, uid: str, *, channel: str = "qidian") -> list[dict]:
        """Download uplink envelopes directly using wire codec without auto-sending data_ack."""
        uplink = account_paths(self.workbench_id, uid, channel=channel)["uplink_path"]
        client = self.gateway.client(uplink)
        codec = self.wire_codec(uid, channel=channel)
        items = []
        while True:
            downloaded = client.download()
            if downloaded is None:
                break
            env = codec.unpack(downloaded.content)
            fp = digest({k: v for k, v in env.items() if k not in ("created_at", "expires_at", "transport_replay")})
            items.append({"envelope": env, "id": env["message_id"], "fingerprint": fp})
        return items

    def send_data_ack(self, uid: str, items: list[dict[str, str]], *, channel: str = "qidian") -> str:
        return self.upload_manifest(
            uid,
            {
                "op": "data_ack",
                "items": [{"id": it["id"], "fingerprint": it["fingerprint"]} for it in items],
            },
            channel=channel,
        )


def _install_native_send_spy(host, clock: ManualClock, recorded: list[dict]) -> None:
    """Intercept only the terminal device submission while keeping real host/ledger/port guards."""

    def fake_native_send(command: dict) -> dict[str, object]:
        assert host.port.execution_permission(command) is True
        recorded.append(dict(command))
        seq = len(recorded)
        return {
            "status": "sent",
            "native_id": f"qd:{880000 + seq}",
            "executed_at": clock(),
            "evidence": f"qidian-native-action:synth-trace-{seq}",
        }

    host.port.native_send = fake_native_send


@asynccontextmanager
async def _collector_harness(
    tmp_path,
    *,
    account_uids: tuple[str, ...] = ("11",),
    clock: ManualClock | None = None,
    gateway: _MemoryFileGateway | None = None,
    store: Store | None = None,
    data_dir=None,
):
    clock = clock or ManualClock()
    gateway = gateway or _MemoryFileGateway()
    root_dir = data_dir or (tmp_path / "collector_data")
    root_dir.mkdir(parents=True, exist_ok=True)
    own_store = store is None
    if store is None:
        store = Store(str(root_dir / "agent.db"), clock=lambda: int(clock() * 1000)).open()
        for uid in account_uids:
            acct = store.create_account(
                channel="qidian",
                label=f"synth-qd-{uid}",
                login_mode="qrcode",
                quota_mb=512,
            )
            store.transition(acct["id"], "running", self_uid=uid, desired_state="running")

    bus = _SyntheticBus()
    settings = _SyntheticSettings()
    loop = asyncio.get_running_loop()
    collector = InstitutionCollectorHost(
        store=store,
        bus=bus,
        loop=loop,
        keys=SYNTH_KEYS,
        config={"contract": CONTRACT, "workbench_name": SYNTH_WORKBENCH_NAME},
        settings=settings,
        data_dir=root_dir,
        legacy_inbox_disabled=lambda: True,
        friends_provider=lambda row: [],
        organization_provider=lambda row: {"org_state": "empty", "org": {"departments": [], "members": []}},
        clock=clock,
        client_factory=gateway.client,
    )
    sent_commands: dict[str, list[dict]] = {}
    await collector.start()
    try:
        for (aid, uid), host in collector.hosts.items():
            bucket: list[dict] = []
            sent_commands[uid] = bucket
            _install_native_send_spy(host, clock, bucket)
        yield SimpleNamespace(
            collector=collector,
            store=store,
            bus=bus,
            settings=settings,
            clock=clock,
            gateway=gateway,
            data_dir=root_dir,
            sent_commands=sent_commands,
            host_for=lambda uid: next(h for (_, u), h in collector.hosts.items() if u == uid),
        )
    finally:
        gateway.all_downlinks_offline = False
        gateway.downlink_offline_paths.clear()
        await collector.stop()
        if own_store:
            store.close()


def _account_claim_view(directory_payload: dict, uid: str, *, channel: str = "qidian") -> dict:
    for item in directory_payload["accounts"]:
        if item["account_uid"] == uid and item["channel"] == channel:
            return item["claim"]
    raise AssertionError(f"Account {channel}:{uid} missing from directory payload")


# ---------------------------------------------------------------------------
# (1) 失联消费端自动释放与新消费端重新接入
# ---------------------------------------------------------------------------
def test_silent_consumer_lease_expires_and_new_consumer_reclaims(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_000_000.0)
        async with _collector_harness(tmp_path, account_uids=("11",), clock=clock) as env:
            host = env.host_for("11")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )
            consumer_b = _SyntheticConsumer(
                consumer_id="consumer_bravo",
                holder_id="holder-bravo",
                owner_user_id="trader-bravo",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            # A claims account 11 at t=0 and then goes completely silent (no heartbeats, no uplink reads/ACKs).
            ctx_a = "ctx_alpha_initial_01"
            consumer_a.send_claim_account("11", expected_generation=0, context_id=ctx_a)
            await host.run_once()
            replies_a = consumer_a.drain_claim_replies("11")
            assert len(replies_a) == 1
            assert replies_a[0]["payload"]["status"] == "granted"
            assert replies_a[0]["payload"]["generation"] == 1

            # Before lease expiry (t=15s, 29s): B polls sync_account_claims and tries premature claim_account.
            for step in (15.0, 14.0):
                clock.advance(step)
                consumer_b.send_sync_claims("11")
                await host.run_once()
                dir_reply = consumer_b.drain_claim_replies("11")[-1]["payload"]
                assert _account_claim_view(dir_reply, "11") == {
                    "state": "occupied",
                    "consumer_id": "consumer_alpha",
                    "holder_id": "holder-alpha",
                    "generation": 1,
                }

            consumer_b.send_claim_account("11", expected_generation=1, context_id="ctx_bravo_premature")
            await host.run_once()
            premature = consumer_b.drain_claim_replies("11")[-1]["payload"]
            assert premature["status"] == "conflict"
            assert premature["reason"] == "ACCOUNT_OCCUPIED"

            # Half-period (t=30s): probe stage triggers, seat remains occupied during [30s, 59s].
            clock.advance(1.0)  # t = +30s
            assert env.collector.reconcile_claim_liveness() is False
            row_mid = env.collector.publisher.claims.rows()[("qidian", "11")]
            assert row_mid["probe_at"] == pytest.approx(clock())
            assert row_mid["probe_id"] is not None

            for step in (15.0, 14.0):  # t = +45s, +59s
                clock.advance(step)
                consumer_b.send_sync_claims("11")
                await host.run_once()
                dir_reply = consumer_b.drain_claim_replies("11")[-1]["payload"]
                assert _account_claim_view(dir_reply, "11")["state"] == "occupied"

            # Full offline period (t=61s) with healthy collector control polling: seat auto-releases to free.
            clock.advance(2.0)  # t = +61s
            await host.run_once()
            consumer_b.send_sync_claims("11")
            await host.run_once()
            released_dir = consumer_b.drain_claim_replies("11")[-1]["payload"]
            assert _account_claim_view(released_dir, "11") == {
                "state": "free",
                "generation": 2,
            }

            # Retired context check 1: late command carrying old context_id is cancelled as account-selection-changed.
            late_cmd_id = consumer_a.upload_command("11", context_id=ctx_a, peer_id="9000101")
            await host.run_once()
            assert env.sent_commands["11"] == []
            uplink_envelopes = consumer_a.drain_uplink_raw("11")
            receipts = [
                item["envelope"]["payload"]
                for item in uplink_envelopes
                if item["envelope"]["kind"] == "receipt"
                and item["envelope"]["payload"].get("command_id") == late_cmd_id
            ]
            assert len(receipts) == 1
            assert receipts[0]["status"] == "cancelled"
            assert receipts[0]["evidence"] == "account-selection-changed"

            # Retired context check 2: old context_id cannot be used to reclaim even with the new generation.
            consumer_a.send_claim_account("11", expected_generation=2, context_id=ctx_a)
            await host.run_once()
            reclaim_old = consumer_a.drain_claim_replies("11")[-1]["payload"]
            assert reclaim_old["status"] == "conflict"
            assert reclaim_old["reason"] == "ACCOUNT_CLAIM_RETIRED_CONTEXT"

            # Consumer B claims with new generation=2 and fresh context_id -> granted (generation=3) & context active.
            ctx_b = "ctx_bravo_active_01"
            consumer_b.send_claim_account("11", expected_generation=2, context_id=ctx_b)
            await host.run_once()
            grant_b = consumer_b.drain_claim_replies("11")[-1]["payload"]
            assert grant_b["status"] == "granted"
            assert grant_b["generation"] == 3
            assert grant_b["context_id"] == ctx_b

            # Consumer B can now execute a command under the newly activated context.
            active_cmd_id = consumer_b.upload_command("11", context_id=ctx_b, peer_id="9000102")
            await host.run_once()
            assert [c["command_id"] for c in env.sent_commands["11"]] == [active_cmd_id]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# (2) 活跃消费端通过 sync_account_claims 保活（含跨同工作台另一账号路由送达）
# ---------------------------------------------------------------------------
def test_active_consumer_keepalive_via_cross_account_sync_claims(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_010_000.0)
        async with _collector_harness(tmp_path, account_uids=("11", "22"), clock=clock) as env:
            host_11 = env.host_for("11")
            host_22 = env.host_for("22")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            # Consumer A claims account 22, then never touches account 22's queues directly.
            consumer_a.send_claim_account("22", expected_generation=0, context_id="ctx_alpha_acct22")
            await host_22.run_once()
            grant = consumer_a.drain_claim_replies("22")[-1]["payload"]
            assert grant["status"] == "granted"
            assert grant["generation"] == 1

            # Every 20s across 160s (> 120s), Consumer A sends sync_account_claims ONLY to sibling account 11.
            for _ in range(8):
                clock.advance(20.0)
                consumer_a.send_sync_claims("11")
                await host_11.run_once()
                await host_22.run_once()
                assert env.collector.reconcile_claim_liveness() is False

                replies_11 = consumer_a.drain_claim_replies("11")
                assert replies_11
                claim_22 = _account_claim_view(replies_11[-1]["payload"], "22")
                assert claim_22 == {
                    "state": "occupied",
                    "consumer_id": "consumer_alpha",
                    "holder_id": "holder-alpha",
                    "generation": 1,
                }

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# (3) 静默单消费端不发 sync_account_claims、仅靠消费上行探测/消息并回传 data_ack 保活；
#     以及重复 ACK 已确认（acked=1）的历史旧包不能伪造新存活心跳
# ---------------------------------------------------------------------------
def test_silent_single_consumer_keepalive_via_probe_data_ack_and_rejects_replayed_ack(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_020_000.0)
        async with _collector_harness(tmp_path, account_uids=("11",), clock=clock) as env:
            host = env.host_for("11")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            # Claim account 11 and consume + ACK the initial context_ready so uplink queue starts empty.
            consumer_a.send_claim_account("11", expected_generation=0, context_id="ctx_alpha_ack_only")
            await host.run_once()
            assert consumer_a.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"

            initial_uplinks = [
                pkt
                for pkt in consumer_a.drain_uplink_raw("11")
                if pkt["envelope"]["payload"].get("op") != "data_ack"
            ]
            assert len(initial_uplinks) == 1
            assert initial_uplinks[0]["envelope"]["payload"]["op"] == "context_ready"
            consumer_a.send_data_ack("11", initial_uplinks)
            await host.run_once()
            historical_acked_item = initial_uplinks[0]

            # Across 155s (> 120s), Consumer A sends ZERO sync_account_claims / commands.
            # Every ~31s collector emits a context_ready liveness probe; Consumer A downloads it and returns data_ack.
            probes_observed = 0
            for _ in range(5):
                clock.advance(31.0)
                await host.run_once()
                assert env.collector.reconcile_claim_liveness() is False

                probe_packets = [
                    pkt
                    for pkt in consumer_a.drain_uplink_raw("11")
                    if pkt["envelope"]["payload"].get("op") != "data_ack"
                ]
                assert len(probe_packets) == 1
                assert probe_packets[0]["envelope"]["payload"]["op"] == "context_ready"
                assert probe_packets[0]["id"].startswith("ip-context-lease-1-")
                probes_observed += 1

                clock.advance(1.0)
                consumer_a.send_data_ack("11", probe_packets)
                await host.run_once()
                assert env.collector.reconcile_claim_liveness() is False

                stored = env.collector.publisher.claims.rows()[("qidian", "11")]
                assert stored["consumer_id"] == "consumer_alpha"
                assert stored["generation"] == 1
                assert stored["probe_at"] is None

            assert probes_observed == 5

            # Negative check: Consumer A now stops acknowledging new probes and instead replays data_ack
            # referencing the already-acked (acked=1) historical packet. It must NOT forge liveness.
            last_valid_seen = env.collector.publisher.claims.rows()[("qidian", "11")]["last_seen_at"]

            clock.advance(31.0)
            await host.run_once()
            assert env.collector.reconcile_claim_liveness() is False  # issues new probe at +31s

            for step in (15.0, 16.0):  # +46s, +62s since last valid ACK
                clock.advance(step)
                consumer_a.send_data_ack("11", [historical_acked_item])
                await host.run_once()
                row_check = env.collector.publisher.claims.rows()[("qidian", "11")]
                assert row_check["last_seen_at"] == pytest.approx(last_valid_seen)

            assert env.collector.reconcile_claim_liveness() is True
            final_row = env.collector.publisher.claims.rows()[("qidian", "11")]
            assert final_row["consumer_id"] is None
            assert final_row["generation"] == 2

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# (4) 采集端自身下行断网/未完成控制轮询（或刚重启处于启动宽限期内）时不误踢
# ---------------------------------------------------------------------------
def test_collector_downlink_unpolled_or_boot_grace_does_not_false_expire(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_030_000.0)
        gateway = _MemoryFileGateway()
        data_dir = tmp_path / "collector_persist"
        store = Store(str(tmp_path / "persist_agent.db"), clock=lambda: int(clock() * 1000)).open()
        try:
            acct = store.create_account(
                channel="qidian",
                label="synth-qd-11",
                login_mode="qrcode",
                quota_mb=512,
            )
            store.transition(acct["id"], "running", self_uid="11", desired_state="running")

            # Part A: Collector stops completing poll(control_intake=True) across 150s (> 120s).
            async with _collector_harness(
                tmp_path,
                account_uids=("11",),
                clock=clock,
                gateway=gateway,
                store=store,
                data_dir=data_dir,
            ) as env:
                host = env.host_for("11")
                consumer_a = _SyntheticConsumer(
                    consumer_id="consumer_alpha",
                    holder_id="holder-alpha",
                    owner_user_id="trader-alpha",
                    gateway=gateway,
                    clock=clock,
                    work_dir=tmp_path,
                )
                consumer_a.send_claim_account("11", expected_generation=0, context_id="ctx_alpha_net_outage")
                await host.run_once()
                assert consumer_a.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"

                # Half-period probe emitted at +31s, then collector downlink fails for 150s.
                clock.advance(31.0)
                assert env.collector.reconcile_claim_liveness() is False
                gateway.all_downlinks_offline = True

                for step in (30.0, 45.0, 75.0):  # +61s, +106s, +181s (> 120s without successful control poll)
                    clock.advance(step)
                    res = await host.run_once()
                    assert "FILE_GATEWAY_DOWNLINK_UNAVAILABLE" in res["errors"]
                    assert env.collector.reconcile_claim_liveness() is False
                    row = env.collector.publisher.claims.rows()[("qidian", "11")]
                    assert row["consumer_id"] == "consumer_alpha"
                    assert row["generation"] == 1

            # Part B: Collector restarts 200s later; boot grace period must protect existing claim.
            clock.advance(200.0)
            gateway.all_downlinks_offline = False
            async with _collector_harness(
                tmp_path,
                account_uids=("11",),
                clock=clock,
                gateway=gateway,
                store=store,
                data_dir=data_dir,
            ) as env2:
                host2 = env2.host_for("11")
                for step in (10.0, 20.0, 25.0):  # +10s, +30s, +55s after boot (< 60s boot grace)
                    clock.advance(step)
                    await host2.run_once()
                    assert env2.collector.reconcile_claim_liveness() is False
                    row = env2.collector.publisher.claims.rows()[("qidian", "11")]
                    assert row["consumer_id"] == "consumer_alpha"
                    assert row["generation"] == 1

                # Once full 60s post-boot grace & probe window elapse with healthy polls and no consumer heartbeat:
                clock.advance(10.0)  # +65s after boot
                await host2.run_once()
                assert env2.collector.reconcile_claim_liveness() is True
                row = env2.collector.publisher.claims.rows()[("qidian", "11")]
                assert row["consumer_id"] is None
                assert row["generation"] == 2
        finally:
            store.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# (5) 原生发送未排空（quiescent() == False）保护
# ---------------------------------------------------------------------------
def test_non_quiescent_native_port_defers_expiry_until_drained(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_040_000.0)
        async with _collector_harness(tmp_path, account_uids=("11",), clock=clock) as env:
            host = env.host_for("11")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            consumer_a.send_claim_account("11", expected_generation=0, context_id="ctx_alpha_quiescent")
            await host.run_once()
            assert consumer_a.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"

            # Simulate an in-flight native submission tracked in QTradeNativePort._account_tasks.
            inflight_marker = object()
            with host.port._future_lock:
                host.port._account_tasks.setdefault(host.port._task_scope, (env.bus, set()))[1].add(inflight_marker)
            assert host.port.quiescent() is False

            try:
                clock.advance(31.0)
                await host.run_once()
                assert env.collector.reconcile_claim_liveness() is False  # probe recorded

                clock.advance(35.0)  # +66s: lease expired, control polling healthy, but quiescent() is False
                await host.run_once()
                assert env.collector.reconcile_claim_liveness() is False
                still_held = env.collector.publisher.claims.rows()[("qidian", "11")]
                assert still_held["consumer_id"] == "consumer_alpha"
                assert still_held["generation"] == 1
            finally:
                host.port._native_finished(inflight_marker)

            assert host.port.quiescent() is True
            assert env.collector.reconcile_claim_liveness() is True
            released = env.collector.publisher.claims.rows()[("qidian", "11")]
            assert released["consumer_id"] is None
            assert released["generation"] == 2

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# (6) 存量 8 列 account_claim 旧表升级兼容
# ---------------------------------------------------------------------------
def test_legacy_8_column_account_claim_schema_upgrade_and_lease_expiry(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_050_000.0)
        data_dir = tmp_path / "legacy_upgrade_data"
        snap_root = data_dir / "institution-path-v1" / SYNTH_KEYS.institution_id / SYNTH_WORKBENCH_ID
        snap_root.mkdir(parents=True, mode=0o700)
        snap_db_path = snap_root / "snapshots.sqlite3"

        # Hand-craft the legacy 8-column account_claim schema with an occupied row.
        legacy_ctx = "ctx_legacy_8col_01"
        legacy_version = int((clock() - 120) * 1_000_000)
        con = sqlite3.connect(snap_db_path)
        try:
            with con:
                con.execute(
                    """CREATE TABLE account_claim(
                        channel TEXT NOT NULL,
                        uid TEXT NOT NULL,
                        consumer_id TEXT UNIQUE,
                        holder_id TEXT,
                        generation INTEGER NOT NULL,
                        context_id TEXT,
                        context_version INTEGER,
                        release_fingerprint TEXT,
                        PRIMARY KEY(channel, uid)
                    )"""
                )
                con.execute(
                    "INSERT INTO account_claim VALUES(?,?,?,?,?,?,?,NULL)",
                    ("qidian", "11", "consumer_legacy", "holder-legacy", 4, legacy_ctx, legacy_version),
                )
            before_cols = [r[1] for r in con.execute("PRAGMA table_info(account_claim)")]
            assert len(before_cols) == 8
        finally:
            con.close()
        snap_db_path.chmod(0o600)

        gateway = _MemoryFileGateway()
        # Initialize SnapshotPublisher / AccountClaims directly first to verify lossless ALTER TABLE migration.
        publisher = SnapshotPublisher(
            snap_root,
            SYNTH_KEYS,
            SYNTH_WORKBENCH_ID,
            SYNTH_WORKBENCH_NAME,
            gateway.client,
            clock=clock,
        )
        with publisher.db() as db:
            upgraded_cols = {r[1] for r in db.execute("PRAGMA table_info(account_claim)")}
        assert {
            "claimed_at",
            "last_seen_at",
            "renewal_challenge",
            "probe_id",
            "probe_at",
        }.issubset(upgraded_cols)
        assert len(upgraded_cols) == 13

        migrated = publisher.claims.rows()[("qidian", "11")]
        assert migrated["consumer_id"] == "consumer_legacy"
        assert migrated["holder_id"] == "holder-legacy"
        assert migrated["generation"] == 4
        assert migrated["context_id"] == legacy_ctx
        assert migrated["claimed_at"] == pytest.approx(clock())
        assert migrated["last_seen_at"] == pytest.approx(clock())

        # Start full collector host over the migrated DB: occupancy is preserved at boot, then expires after 60s.
        async with _collector_harness(
            tmp_path,
            account_uids=("11",),
            clock=clock,
            gateway=gateway,
            data_dir=data_dir,
        ) as env:
            host = env.host_for("11")
            assert env.collector.publisher.claims.public(env.collector.publisher.claims.rows()[("qidian", "11")]) == {
                "state": "occupied",
                "consumer_id": "consumer_legacy",
                "holder_id": "holder-legacy",
                "generation": 4,
            }

            clock.advance(31.0)
            await host.run_once()
            assert env.collector.reconcile_claim_liveness() is False
            assert env.collector.publisher.claims.rows()[("qidian", "11")]["consumer_id"] == "consumer_legacy"

            clock.advance(31.0)  # +62s total silence after boot
            await host.run_once()
            assert env.collector.reconcile_claim_liveness() is True

            after = env.collector.publisher.claims.rows()[("qidian", "11")]
            assert after["consumer_id"] is None
            assert after["generation"] == 5
            with env.collector.publisher.db() as db:
                retired = db.execute(
                    "SELECT 1 FROM account_claim_retired WHERE channel='qidian' AND uid='11' AND context_id=?",
                    (legacy_ctx,),
                ).fetchone()
            assert retired is not None

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 独立审查规格边界反例 A:
# 探测发出 10s 后完成过一次轮询（t=42s，未到期），随后采集端下行断网（t=43s..61s），
# 消费端在 t=45s 正常发出心跳/ACK 滞留在远端队列；在 t=61s 采集端自身下行故障期间绝不得误释放
# ---------------------------------------------------------------------------
def test_downlink_outage_after_mid_window_poll_must_not_false_expire_at_deadline(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_060_000.0)
        async with _collector_harness(tmp_path, account_uids=("11",), clock=clock) as env:
            host = env.host_for("11")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            consumer_a.send_claim_account("11", expected_generation=0, context_id="ctx_alpha_mid_outage")
            await host.run_once()
            assert consumer_a.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"
            init_pkts = consumer_a.drain_uplink_raw("11")
            consumer_a.send_data_ack("11", init_pkts)
            await host.run_once()

            # t = +30s: half-period probe emitted.
            clock.advance(OFFLINE_SECONDS / 2)
            assert env.collector.reconcile_claim_liveness() is False
            probe_pkts = consumer_a.drain_uplink_raw("11")
            assert len(probe_pkts) == 1

            # t = +42s (>= probe_at + HEARTBEAT_SECONDS, still 18s before 60s lease expiry): collector polls cleanly.
            clock.advance(HEARTBEAT_SECONDS + 2.0)
            await host.run_once()

            # t = +43s: collector's own downlink breaks; t = +45s: consumer A is alive and uploads data_ack + heartbeat!
            clock.advance(1.0)
            env.gateway.all_downlinks_offline = True
            clock.advance(2.0)
            consumer_a.send_data_ack("11", probe_pkts)
            consumer_a.send_sync_claims("11")

            # t = +61s: collector is STILL offline on downlink (every run_once fails with FILE_GATEWAY_DOWNLINK_UNAVAILABLE).
            clock.advance(16.0)
            res = await host.run_once()
            assert "FILE_GATEWAY_DOWNLINK_UNAVAILABLE" in res["errors"]

            # Because collector has not completed any control poll covering [43s, 61s], it MUST NOT evict Consumer A.
            assert env.collector.reconcile_claim_liveness() is False
            row = env.collector.publisher.claims.rows()[("qidian", "11")]
            assert row["consumer_id"] == "consumer_alpha"
            assert row["generation"] == 1

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 独立审查规格边界反例 B:
# 同一轮 poll(control_intake=True) 批次中既有消费端 B 的 sync_account_claims，
# 又有当前占用方 A 在租约期内发出的同上下文有效 command，绝不得因批内处理顺序抢跑误踢 A
# ---------------------------------------------------------------------------
def test_same_poll_batch_active_command_must_not_be_preempted_by_peer_sync(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_070_000.0)
        async with _collector_harness(tmp_path, account_uids=("11",), clock=clock) as env:
            host = env.host_for("11")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )
            consumer_b = _SyntheticConsumer(
                consumer_id="consumer_bravo",
                holder_id="holder-bravo",
                owner_user_id="trader-bravo",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            ctx_a = "ctx_alpha_same_batch"
            consumer_a.send_claim_account("11", expected_generation=0, context_id=ctx_a)
            await host.run_once()
            assert consumer_a.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"

            # t = +30s: probe emitted; t = +50s: empty control poll completes.
            clock.advance(30.0)
            assert env.collector.reconcile_claim_liveness() is False
            clock.advance(20.0)
            await host.run_once()

            # t = +58s (within 60s lease!): B queues sync_account_claims and A queues a valid command under ctx_a.
            clock.advance(8.0)
            consumer_b.send_sync_claims("11")
            cmd_id = consumer_a.upload_command("11", context_id=ctx_a, peer_id="9000101")

            # Collector polls at t = +60.5s, fetching both envelopes in the very same poll batch.
            clock.advance(2.5)
            await host.run_once()

            row = env.collector.publisher.claims.rows()[("qidian", "11")]
            assert row["consumer_id"] == "consumer_alpha"
            assert row["generation"] == 1
            assert [c["command_id"] for c in env.sent_commands["11"]] == [cmd_id]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 独立审查规格边界反例 C:
# 当前占用实例 A 在 60s 边界发送合法的 claim_account 续租心跳时，
# 采集端绝不得在 _sync_request 中先调 reconcile_claim_liveness() 把续租者本人自踢并作废原 context_id
# ---------------------------------------------------------------------------
def test_holder_own_claim_account_renewal_at_boundary_must_not_self_evict(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_080_000.0)
        async with _collector_harness(tmp_path, account_uids=("11",), clock=clock) as env:
            host = env.host_for("11")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            ctx_a = "ctx_alpha_self_renew"
            consumer_a.send_claim_account("11", expected_generation=0, context_id=ctx_a)
            await host.run_once()
            assert consumer_a.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"

            # t = +30s: probe emitted; t = +50s: empty control poll completes.
            clock.advance(30.0)
            assert env.collector.reconcile_claim_liveness() is False
            clock.advance(20.0)
            await host.run_once()

            # t = +60.5s: Consumer A itself sends a valid claim_account renewal heartbeat (no competing consumer).
            clock.advance(10.5)
            consumer_a.send_claim_account("11", expected_generation=1, context_id=ctx_a)
            await host.run_once()

            renewal_reply = consumer_a.drain_claim_replies("11")[-1]["payload"]
            assert renewal_reply["status"] == "granted"
            assert renewal_reply["context_id"] == ctx_a
            row = env.collector.publisher.claims.rows()[("qidian", "11")]
            assert row["consumer_id"] == "consumer_alpha"
            assert row["context_id"] == ctx_a

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 独立审查规格边界反例 D:
# 早已过期（expires_at <= now）的迟到旧命令仅走 EXPIRED_SETTLEMENT 落过期失败回执，
# 绝不得用当前采集端轮询时刻伪造新鲜心跳、抹掉已发出的存活探测并阻碍失联席位按期释放
# ---------------------------------------------------------------------------
def test_expired_stale_command_settlement_must_not_forge_fresh_liveness(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_090_000.0)
        async with _collector_harness(tmp_path, account_uids=("11",), clock=clock) as env:
            host = env.host_for("11")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            ctx_a = "ctx_alpha_expired_cmd"
            consumer_a.send_claim_account("11", expected_generation=0, context_id=ctx_a)
            await host.run_once()
            assert consumer_a.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"

            # At t = +1s, Consumer A builds a short-lived command (expires at t = +11s), then crashes permanently.
            # Network transit stalls that packet until t = +45s.
            clock.advance(1.0)
            cid = "cmd-stale-expired-01"
            created_at = clock()
            expires_at = created_at + 10.0  # expires at +11s
            binding = consumer_a.service_binding("11")
            content_hash = digest({"command_id": cid, "peer_id": "9000101", "text": "SYNTH_STALE_01"})
            cmd_payload = {
                "owner_user_id": binding.owner_user_id,
                "workbench_id": SYNTH_WORKBENCH_ID,
                "account_uid": "11",
                "kind": "send_text",
                "op": "send_text",
                "context_id": ctx_a,
                "command_id": cid,
                "peer_id": "9000101",
                "text": "SYNTH_STALE_01",
                "content_hash": content_hash,
                "control_version": 1,
                "expires_at": expires_at,
                "transport": "oss",
                "account_epoch": 0,
                "business_version": "2.2",
                "source_watermark": 0,
            }
            stale_env = envelope(
                binding,
                "command",
                cmd_payload,
                message_id=f"msg-{cid}",
                peer_id="9000101",
                command_id=cid,
                content_hash=content_hash,
                control_version=1,
                created_at=created_at,
                expires_at=expires_at,
            )
            stale_blob = consumer_a.service_codec("11").pack(stale_env)

            # t = +30s: probe emitted.
            clock.advance(29.0)
            await host.run_once()
            assert env.collector.reconcile_claim_liveness() is False

            # t = +45s: the long-expired (since +11s) command finally lands in downlink and gets settled as expired.
            clock.advance(15.0)
            downlink = account_paths(SYNTH_WORKBENCH_ID, "11")["downlink_path"]
            env.gateway.client(downlink).upload(f"{cid}.bin", stale_blob)
            await host.run_once()
            assert env.sent_commands["11"] == []

            # t = +75s (74s after Consumer A's last real activity at +1s, 64s after the command expired at +11s,
            # and 45s after the +30s probe): seat MUST be expired and free, not falsely extended to +105s.
            clock.advance(30.0)
            await host.run_once()
            assert env.collector.reconcile_claim_liveness() is True
            row = env.collector.publisher.claims.rows()[("qidian", "11")]
            assert row["consumer_id"] is None
            assert row["generation"] == 2

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 增补独立验收 E:
# 席位超时释放为 free 后、新消费端尚未认领的空窗期内，迟到旧 context_id 的 session_reset
# 必须被拦截（不得推进物理 account_epoch），不影响后续新消费端在原 epoch 下正常接入发送
# ---------------------------------------------------------------------------
def test_retired_context_late_session_reset_rejected_while_seat_free(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_100_000.0)
        async with _collector_harness(tmp_path, account_uids=("11",), clock=clock) as env:
            host = env.host_for("11")
            consumer_a = _SyntheticConsumer(
                consumer_id="consumer_alpha",
                holder_id="holder-alpha",
                owner_user_id="trader-alpha",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )
            consumer_b = _SyntheticConsumer(
                consumer_id="consumer_bravo",
                holder_id="holder-bravo",
                owner_user_id="trader-bravo",
                gateway=env.gateway,
                clock=clock,
                work_dir=tmp_path,
            )

            ctx_a = "ctx_alpha_late_reset"
            consumer_a.send_claim_account("11", expected_generation=0, context_id=ctx_a)
            await host.run_once()
            assert consumer_a.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"

            # Expire Consumer A's lease -> seat becomes free (generation=2), no Consumer B yet.
            clock.advance(31.0)
            await host.run_once()
            assert env.collector.reconcile_claim_liveness() is False
            clock.advance(31.0)
            await host.run_once()
            assert env.collector.reconcile_claim_liveness() is True
            assert env.collector.publisher.claims.rows()[("qidian", "11")]["consumer_id"] is None
            assert host.ledger.account_epoch() == 0

            # Late session_reset from retired ctx_a arrives while seat is free.
            now = clock()
            binding_a = consumer_a.service_binding("11")
            reset_payload = {
                "reset_id": "reset-late-retired-01",
                "owner_user_id": binding_a.owner_user_id,
                "workbench_id": SYNTH_WORKBENCH_ID,
                "account_uid": "11",
                "binding_version": 1,
                "expected_account_epoch": 0,
                "account_epoch": 1,
                "transport": "oss",
                "context_id": ctx_a,
                "phase": "request",
            }
            reset_payload["request_hash"] = session_reset_hash(reset_payload)
            reset_env = envelope(
                binding_a,
                "session_reset",
                reset_payload,
                message_id="msg-reset-late-retired-01",
                created_at=now,
                expires_at=now + 60.0,
            )
            downlink = account_paths(SYNTH_WORKBENCH_ID, "11")["downlink_path"]
            env.gateway.client(downlink).upload("reset-late.bin", consumer_a.service_codec("11").pack(reset_env))

            await host.run_once()
            assert host.ledger.account_epoch() == 0
            assert host.ledger.pending_session_resets() == []

            # Consumer B claims and sends at account_epoch=0 cleanly.
            ctx_b = "ctx_bravo_after_late_reset"
            consumer_b.send_claim_account("11", expected_generation=2, context_id=ctx_b)
            await host.run_once()
            assert consumer_b.drain_claim_replies("11")[-1]["payload"]["status"] == "granted"

            cmd_id = consumer_b.upload_command("11", context_id=ctx_b, peer_id="9000102", account_epoch=0)
            await host.run_once()
            assert [c["command_id"] for c in env.sent_commands["11"]] == [cmd_id]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 增补独立验收 F:
# 微信通道 WechatAccountTransport 同样受租约探测约束，且本地 store.pending 中未 ACK 的
# held 命令在每轮 poll 重扫时绝不得伪造新鲜心跳阻碍超时释放
# ---------------------------------------------------------------------------
def test_wechat_channel_held_command_rescan_does_not_forge_liveness(tmp_path):
    async def scenario():
        clock = ManualClock(1_700_110_000.0)
        gateway = _MemoryFileGateway()
        root_dir = tmp_path / "wechat_collector_data"
        root_dir.mkdir(parents=True, exist_ok=True)
        store = Store(str(root_dir / "agent.db"), clock=lambda: int(clock() * 1000)).open()
        try:
            wx_acct = store.create_account(
                channel="wechat",
                label="synth-wx-33",
                login_mode="qrcode",
                quota_mb=256,
            )
            store.transition(wx_acct["id"], "running", self_uid="wx_synth_33", desired_state="running")

            async with _collector_harness(
                tmp_path,
                account_uids=(),
                clock=clock,
                gateway=gateway,
                store=store,
                data_dir=root_dir,
            ) as env:
                host = env.host_for("wx_synth_33")
                consumer_a = _SyntheticConsumer(
                    consumer_id="consumer_wx_alpha",
                    holder_id="holder-wx-alpha",
                    owner_user_id="trader-wx-alpha",
                    gateway=gateway,
                    clock=clock,
                    work_dir=tmp_path,
                )

                ctx_wx = "ctx_wx_held_rescan_01"
                consumer_a.send_claim_account(
                    "wx_synth_33",
                    expected_generation=0,
                    context_id=ctx_wx,
                    channel="wechat",
                )
                await host.run_once()
                grant = consumer_a.drain_claim_replies("wx_synth_33", channel="wechat")[-1]["payload"]
                assert grant["status"] == "granted"
                assert grant["generation"] == 1

                init_pkts = [
                    p
                    for p in consumer_a.drain_uplink_raw("wx_synth_33", channel="wechat")
                    if p["envelope"]["payload"].get("op") != "data_ack"
                ]
                consumer_a.send_data_ack("wx_synth_33", init_pkts, channel="wechat")
                await host.run_once()

                # Seed an unknown command + waiting outbound echo on this peer so the next command stays 'held'
                # (unacked in store.pending across every subsequent poll).
                wx_peer = wechat_peer("wxid_synth_target_01")
                with host.ledger._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    seed_cmd = {
                        "owner_user_id": host.binding.owner_user_id,
                        "workbench_id": SYNTH_WORKBENCH_ID,
                        "account_uid": "wx_synth_33",
                        "channel": "wechat",
                        "kind": "send_text",
                        "op": "send_text",
                        "context_id": ctx_wx,
                        "command_id": "cmd-wx-prior-unknown",
                        "peer_id": wx_peer,
                        "text": "SYNTH_WX_PRIOR",
                        "content_hash": digest({"k": "wx-prior"}),
                        "control_version": 1,
                        "expires_at": clock() + 300.0,
                        "transport": "oss",
                        "account_epoch": 0,
                        "business_version": "2.2",
                        "source_watermark": 0,
                    }
                    host.ledger._record(
                        db,
                        seed_cmd,
                        host.ledger._fingerprint(seed_cmd),
                        "unknown",
                        "no-conclusive-native-evidence",
                    )
                state = host.ledger.stage_out(
                    {
                        "event_id": "evt-wx-waiting-01",
                        "peer_id": wx_peer,
                        "direction": "out",
                        "text": "SYNTH_WX_ECHO",
                        "ext_msg_id": "wxseq:1001",
                        "occurred_at": clock(),
                    },
                    wait_seconds=5,
                )
                assert state == "waiting"

                # At t = +2s Consumer A submits a new command (becomes held in store.pending), then dies permanently.
                clock.advance(2.0)
                consumer_a.upload_command(
                    "wx_synth_33",
                    context_id=ctx_wx,
                    peer_id=wx_peer,
                    ttl=300.0,
                    channel="wechat",
                )
                await host.run_once()
                assert env.sent_commands["wx_synth_33"] == []

                def read_claim():
                    return env.collector.publisher.claims.rows()[("wechat", "wx_synth_33")]

                held_row = read_claim()
                assert held_row["consumer_id"] is not None
                assert held_row["generation"] == 1
                assert held_row["last_seen_at"] == clock()

                # Subsequent ticks at +18s, +33s (probe), +48s, +64s repeatedly rescan that unacked held command.
                # Rescanning local pending rows MUST NOT refresh last_seen_at; seat must expire at +64s.
                for step in (16.0, 15.0):  # +18s, +33s
                    clock.advance(step)
                    await host.run_once()
                    assert env.collector.reconcile_claim_liveness() is False

                probe_pkts = [
                    p
                    for p in consumer_a.drain_uplink_raw("wx_synth_33", channel="wechat")
                    if p["envelope"]["payload"].get("op") != "data_ack"
                ]
                assert len(probe_pkts) == 1
                assert probe_pkts[0]["envelope"]["payload"]["op"] == "context_ready"

                clock.advance(15.0)  # +48s
                await host.run_once()
                assert env.collector.reconcile_claim_liveness() is False

                # 第 59 秒仍属于原持有人，重扫旧指令不能续租。
                clock.advance(13.0)
                await host.run_once()
                assert env.collector.reconcile_claim_liveness() is False
                before_expiry = read_claim()
                assert before_expiry["consumer_id"] == held_row["consumer_id"]
                assert before_expiry["holder_id"] == held_row["holder_id"]
                assert before_expiry["generation"] == 1
                assert before_expiry["last_seen_at"] == held_row["last_seen_at"]
                assert clock() - before_expiry["last_seen_at"] == 59.0

                # 第 62 秒时探针已发出 31 秒，后台巡检和本次检查均可先释放。
                clock.advance(3.0)
                await host.run_once()
                env.collector.reconcile_claim_liveness()
                final_row = read_claim()
                assert final_row["consumer_id"] is None
                assert final_row["generation"] == 2
                assert final_row["holder_id"] is None
                assert env.collector.reconcile_claim_liveness() is False
                rechecked = read_claim()
                assert rechecked["consumer_id"] is None and rechecked["holder_id"] is None
                assert rechecked["generation"] == 2
        finally:
            store.close()

    asyncio.run(scenario())


