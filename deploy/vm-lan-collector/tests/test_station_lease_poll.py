"""采集站的队列深度优化不能丢掉真实的控制轮询证据。"""
import asyncio
from collections import deque
from types import SimpleNamespace
import secrets

import pytest

from qtrade_agent.ossbox.institution_native_port import InstitutionNativePort
from qtrade_agent.ossbox.institution_receiver import QidianCollectorBridge, QidianReceiverLedger, QidianTransport
from qtrade_agent.ossbox.institution_snapshots import SnapshotPublisher
from qtrade_agent.ossbox.institution_sync import InstitutionAccountSync
from relay.file_gateway import DownloadedFile, FileGatewayError
from relay.gateway_paths import CONTRACT, InstitutionKeys
from relay.protocol import ProtocolError, envelope
from server.file_gateway_transport import CollectorNotReady
from station_intake_prefix import install_intake_prefix


class LocalQueue:
    """只替换文件网关的外部存取，协议签封、接收日志及席位状态均走 SDK。"""

    def __init__(self, name):
        self.queue_identity = name
        self.files = deque()
        self.reads = self.downloads = 0
        self.depth_error = self.download_error = False

    def pending(self):
        self.reads += 1
        if self.depth_error:
            raise FileGatewayError("LOCAL_DEPTH_UNAVAILABLE")
        return len(self.files)

    def download(self):
        self.downloads += 1
        if self.download_error:
            raise FileGatewayError("LOCAL_DOWNLOAD_UNAVAILABLE")
        return self.files.popleft() if self.files else None

    def upload(self, name, content):
        self.files.append(DownloadedFile(name, content))
        return {"file_key": name}


class Seat:
    channel, uid, context = "qidian", "synthetic-account", "lease-context"
    start = 1_800_000_000.0

    def __init__(self, root):
        self.now = self.start
        self.inbound, self.outbound = LocalQueue("down"), LocalQueue("up")
        keys = InstitutionKeys("test-site", "test-owner", secrets.token_bytes(32), secrets.token_bytes(32))
        binding = keys.binding("test-seat", self.uid)
        publisher = SnapshotPublisher(root, keys, "test-seat", "offline", None, clock=self.clock)
        self.claims = publisher.claims
        self.ledger = QidianReceiverLedger(root / "receiver.sqlite3", binding, clock=self.clock)
        adapter = self.adapter = QidianTransport(binding, self.inbound, self.outbound, root / "publication.sqlite3",
                                                  role="collector", institution_owner=keys.owner_id, clock=self.clock)
        adapter.readiness_guard = adapter.publication_guard = lambda: True
        adapter.ack_observer = lambda stamp: self.claims.touch_delivery_ack(self.channel, self.uid, now=stamp)
        adapter.context_observer = lambda ctx, stamp: self.claims.touch_context(self.channel, self.uid, ctx, now=stamp)
        adapter.consumer_observer = lambda cid, hid, stamp: self.claims.touch_consumer(cid, hid, now=stamp)
        self.port = InstitutionNativePort(binding=binding, store=None, bus=SimpleNamespace(), loop=None, clock=self.clock,
                                          legacy_inbox_disabled=lambda: True, identity_epoch=0)
        bridge = QidianCollectorBridge(ledger=self.ledger, adapters={"oss": adapter},
                                       native_send=self.port.native_send, native_reconcile=self.port.native_reconcile)
        self.host = SimpleNamespace(bridge=bridge, ledger=self.ledger, port=self.port, progress={},
                                    _active=True, _intake_ok=True)
        self.site = SimpleNamespace(publisher=publisher, active=True, hosts={("station", self.uid): self.host},
                                    online=lambda *_: True)
        install_intake_prefix(self.host)
        self.request = {"request_id": "claim-1", "consumer_id": "consumer", "holder_id": "holder",
                        "expected_generation": 0, "context_id": self.context, "context_version": 1,
                        "renewal_challenge": "1" * 32}
        grant = self.claim(self.request)
        assert grant["status"] == "granted" and grant["generation"] == 1
        self.ledger.activate_context(grant["context_id"], grant["context_version"])

    def clock(self):
        return self.now

    def claim(self, request):
        self.claims.validate(request, self.now)
        return self.claims.decide(self.channel, self.uid, request, self.ledger, quiescent=self.port.quiescent)

    def row(self):
        return self.claims.rows()[self.channel, self.uid]

    def reconcile(self):
        return InstitutionAccountSync.reconcile_claim_liveness(self.site)

    def probe(self):
        self.now = self.start + 30
        assert self.reconcile() is False
        row = self.row()
        assert row["probe_at"] == self.now and row["last_seen_at"] == self.start
        assert len(self.outbound.files) == 1
        probe = self.adapter.codec.unpack(self.outbound.files[0].content)
        assert probe["message_id"] == row["probe_id"]
        assert probe["payload"]["op"] == "context_ready"
        assert probe["payload"]["context_id"] == self.context

    def queue_ack(self, *, probe=False):
        with self.adapter.store.db() as db:
            delivery = db.execute("SELECT id,fingerprint FROM ip_delivery WHERE scope=? AND id=?",
                                  (self.adapter.store.scope, self.row()["probe_id"])).fetchone()
        item = dict(delivery) if probe else {"id": "unrelated", "fingerprint": "0" * 64}
        payload = {"contract": CONTRACT, "op": "data_ack", "items": [item]}
        message = envelope(self.ledger.binding, "manifest", payload, message_id="ack-" + secrets.token_hex(8),
                           created_at=self.now, expires_at=self.now + 120)
        self.inbound.upload("ack.bin", self.adapter.codec.pack(message))

    def still_held(self):
        assert self.reconcile() is False
        row = self.row()
        assert row["generation"] == 1 and row["context_id"] == self.context
        assert self.claims.permits(self.channel, self.uid, self.context)

    def journal(self):
        with self.adapter.store.db() as db:
            return [row["state"] for row in db.execute(
                "SELECT state FROM fg_download WHERE scope=? ORDER BY seq", (self.adapter.store.scope,))]


@pytest.fixture
def seat(tmp_path):
    return Seat(tmp_path)


def test_successful_empty_control_poll_expires_one_silent_generation(seat):
    seat.probe()
    seat.now = seat.start + 61
    before = dict(seat.row())
    assert seat.adapter.poll(control_intake=True) == []
    assert seat.inbound.reads == 1 and seat.inbound.downloads == 0
    assert seat.journal() == []
    assert dict(seat.row()) == before
    assert seat.reconcile() is True
    assert seat.adapter.last_control_poll_ok is True
    assert seat.adapter.last_control_poll_at == seat.now
    assert seat.claims.public(seat.row()) == {"state": "free", "generation": 2}
    assert not seat.claims.permits(seat.channel, seat.uid, seat.context)
    assert seat.reconcile() is False
    assert seat.row()["generation"] == 2
    assert seat.claim({**seat.request, "request_id": "replay", "expected_generation": 2})["reason"] == (
        "ACCOUNT_CLAIM_RETIRED_CONTEXT")
    with seat.site.publisher.db() as db:
        retired = db.execute("SELECT context_id FROM account_claim_retired WHERE channel=? AND uid=?",
                             (seat.channel, seat.uid)).fetchall()
        assert [row[0] for row in retired] == [seat.context]
    with pytest.raises(ProtocolError, match="CONTEXT_SUPERSEDED"):
        seat.claims.activate(seat.channel, seat.uid, seat.ledger, seat.context, 2, 0)
    fresh = seat.claim({**seat.request, "request_id": "new", "context_id": "fresh", "expected_generation": 2})
    assert fresh["status"] == "granted" and fresh["generation"] == 3
    assert not seat.claims.permits(seat.channel, seat.uid, seat.context)


@pytest.mark.parametrize("mode", ["receive-only", "normal"])
def test_empty_noncontrol_intake_is_not_a_control_poll(seat, mode):
    seat.probe()
    seat.now += 31
    if mode == "receive-only":
        assert seat.adapter.receive_only() == 0
        assert seat.inbound.downloads == 0 and seat.journal() == []
    else:
        assert seat.adapter.poll(control_intake=False) == []
        assert seat.inbound.downloads == 1
    assert not getattr(seat.adapter, "last_control_poll_ok", False)
    assert getattr(seat.adapter, "last_control_poll_at", None) is None
    seat.still_held()


def test_probe_and_poll_have_independent_deadlines(seat):
    seat.now += 29
    assert seat.adapter.poll(control_intake=True) == []
    seat.still_held()
    assert seat.row()["probe_at"] is None and not seat.outbound.files
    seat.now = seat.start + 61
    seat.still_held()
    assert seat.row()["probe_at"] == seat.now
    seat.now += 29
    assert seat.adapter.poll(control_intake=True) == []
    seat.still_held()
    seat.now += 2
    seat.still_held()
    assert seat.adapter.poll(control_intake=True) == []
    assert seat.reconcile() is True


@pytest.mark.parametrize("age", [-0.5, 60, 90])
def test_stale_or_future_poll_never_releases(seat, age):
    seat.probe()
    seat.now += 31
    seat.adapter.poll(control_intake=True)
    assert seat.adapter.last_control_poll_at == seat.now
    seat.now += age
    seat.still_held()


def test_real_download_empty_fallback_retains_sdk_control_semantics(seat):
    seat.probe()
    seat.now += 31
    seat.inbound.depth_error = True
    assert seat.adapter.poll(control_intake=True) == []
    assert seat.inbound.downloads == 1 and seat.journal() == ["EMPTY"]
    assert seat.adapter.last_control_poll_at == seat.now and seat.adapter.last_control_poll_ok
    assert seat.row()["last_seen_at"] == seat.start
    assert seat.reconcile() is True


@pytest.mark.parametrize("prior_success", [False, True])
@pytest.mark.parametrize("blocked", ["partial", "download-error", "not-ready"])
def test_a_failed_or_incomplete_poll_never_inherits_a_previous_drain(seat, prior_success, blocked):
    seat.probe()
    seat.now += 31
    if prior_success:
        seat.queue_ack()
        assert seat.adapter.poll(1, control_intake=True) == []
        assert seat.adapter.last_control_poll_ok and seat.adapter.last_control_poll_at == seat.now
        seat.now += 1
    before = dict(seat.row())
    if blocked == "partial":
        seat.queue_ack()
        seat.queue_ack()
        assert seat.adapter.poll(1, control_intake=True) == []
        assert len(seat.inbound.files) == 1
        assert seat.host.progress["intake_prefix"]["depth"] == 2
    elif blocked == "download-error":
        seat.inbound.depth_error = seat.inbound.download_error = True
        with pytest.raises(FileGatewayError, match="LOCAL_DOWNLOAD_UNAVAILABLE"):
            seat.adapter.poll(control_intake=True)
    else:
        seat.adapter.readiness_guard = lambda: False
        with pytest.raises(CollectorNotReady):
            seat.adapter.poll(control_intake=True)
    assert dict(seat.row()) == before
    seat.still_held()


@pytest.mark.parametrize("method", ["same-holder", "probe-ack", "staged-ack"])
def test_verified_renewal_prevents_expiry_and_clears_probe(seat, method):
    seat.probe()
    seat.now += 31
    if method == "same-holder":
        renewal = seat.claim({**seat.request, "request_id": "renew", "expected_generation": 1,
                              "renewal_challenge": "2" * 32})
        assert renewal["status"] == "granted" and renewal["generation"] == 1
    else:
        seat.queue_ack(probe=True)
        if method == "staged-ack":
            assert seat.adapter.receive_only() == 1
            assert seat.journal() == ["STORED"]
            assert seat.row()["last_seen_at"] == seat.start
    assert seat.adapter.poll(control_intake=True) == []
    row = seat.row()
    assert row["last_seen_at"] == seat.now
    assert row["probe_at"] is None and row["probe_id"] is None
    seat.still_held()
    seat.now += 10
    seat.adapter.poll(control_intake=True)
    assert seat.row()["last_seen_at"] == row["last_seen_at"]
    seat.still_held()


@pytest.mark.parametrize("unavailable", ["station", "host", "intake", "offline", "no-port"])
def test_unavailable_station_cannot_expire_a_seat_even_after_a_drained_poll(seat, unavailable):
    seat.probe()
    seat.now += 31
    seat.adapter.poll(control_intake=True)
    assert seat.adapter.last_control_poll_at == seat.now
    if unavailable == "station":
        seat.site.active = False
    elif unavailable == "host":
        seat.host._active = False
    elif unavailable == "intake":
        seat.host._intake_ok = False
    elif unavailable == "offline":
        seat.site.online = lambda *_: False
    else:
        seat.host.port = None
    seat.still_held()


def test_inflight_local_task_holds_the_claim_until_the_coroutine_exits(seat):
    seat.probe()
    seat.now += 31
    port = seat.port

    async def exercise():
        entered, finish = asyncio.Event(), asyncio.Event()

        async def isolated_submit(_):
            entered.set()
            await finish.wait()
            return SimpleNamespace(ok=False, code="GATE_BLOCKED")

        # 只有内存中的本地任务，未装配任何设备、网络或真实总线。
        port.bus.supports_xunjia_v22_guard = True
        port.bus.submit = isolated_submit
        port.loop = asyncio.get_running_loop()
        port.store = SimpleNamespace(
            list_accounts=lambda **_: [{"id": "station", "self_uid": seat.uid, "state": "running"}],
            native_identity=lambda _: {"epoch": 0}, idem_get=lambda *_: None)
        port.execution_permission = lambda _: False
        port.command_factory = lambda *_: SimpleNamespace()
        binding = seat.ledger.binding
        command = dict(owner_user_id=binding.owner_user_id, workbench_id=binding.workbench_id,
                       account_uid=seat.uid, command_id="synthetic-task", peer_id="isolated-peer",
                       kind="send_text", op="send_text", content_hash="0" * 64, control_version=1,
                       text="offline", expires_at=seat.now + 120, transport="oss", account_epoch=0,
                       business_version="2.2", source_watermark=0)
        worker = asyncio.create_task(asyncio.to_thread(port.native_send, command))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not port.quiescent()
            seat.adapter.poll(control_intake=True)
            assert seat.adapter.last_control_poll_at == seat.now
            seat.still_held()
        finally:
            finish.set()
            await asyncio.wait_for(worker, timeout=5)
        assert port.quiescent()
        assert seat.reconcile() is True

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["receive-only", "normal"])
def test_noncontrol_intake_does_not_reuse_an_older_control_result(seat, mode):
    seat.probe()
    seat.now += 31
    seat.adapter.poll(control_intake=True)
    assert seat.adapter.last_control_poll_ok is True
    seat.now += 1
    if mode == "receive-only":
        assert seat.adapter.receive_only() == 0
    else:
        assert seat.adapter.poll() == []
    assert not seat.adapter.last_control_poll_ok
    seat.still_held()


def test_late_poll_completion_cannot_backdate_an_empty_observation(seat):
    seat.probe()
    seat.now = seat.start + 59

    def still_ready():
        if seat.inbound.reads:
            seat.now = seat.start + 61
        return True

    seat.adapter.readiness_guard = still_ready
    seat.adapter.poll(control_intake=True)
    assert seat.now == seat.start + 61
    assert seat.adapter.last_control_poll_at == seat.start + 59
    seat.still_held()
    seat.adapter.poll(control_intake=True)
    assert seat.reconcile() is True


def test_failure_after_zero_depth_never_commits_the_control_poll(seat):
    seat.probe()
    seat.now += 31
    seat.adapter.readiness_guard = lambda: seat.inbound.reads == 0
    with pytest.raises(CollectorNotReady):
        seat.adapter.poll(control_intake=True)
    assert seat.inbound.reads == 1 and seat.inbound.downloads == 0
    assert not seat.adapter.last_control_poll_ok and not seat.journal()
    seat.still_held()


@pytest.mark.parametrize("bad_depth", [False, -1, "0", None])
def test_invalid_pending_response_without_a_successful_download_proves_nothing(seat, bad_depth):
    seat.probe()
    seat.now += 31
    seat.inbound.pending = lambda: bad_depth
    seat.inbound.download_error = True
    with pytest.raises(FileGatewayError, match="LOCAL_DOWNLOAD_UNAVAILABLE"):
        seat.adapter.poll(control_intake=True)
    assert seat.inbound.downloads == 1 and seat.host.progress["intake_prefix"]["depth_query_failed"]
    assert seat.adapter.last_control_poll_ok is False
    seat.still_held()
