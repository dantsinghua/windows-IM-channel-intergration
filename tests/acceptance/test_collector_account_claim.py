"""Account selection through the collector manifest handler and signed directory."""
import asyncio
import threading
import time
import uuid

import pytest
from relay.gateway_paths import CONTRACT, DIRECTORY_PATH
from relay.institution_directory import InstitutionDirectory
from relay.protocol import Codec, digest, envelope
from qtrade_agent.models import Message, Session
from tests.acceptance.relay_private.lab import Queue
from tests.acceptance.test_spec_collector_lifecycle_20261102 import account_host, agent, institution


def collector(agent, root):
    host = institution(agent, root)
    queues = {}
    host.client = host.publisher.client = lambda path: queues.setdefault(path, Queue(path))
    for uid in ("11", "22"):
        child = account_host(host, agent, "qd" + uid, uid)
        child._active = True
        child._replay()
    return host, queues


def claim(client, ctx, *, generation=0):
    return dict(contract=CONTRACT, op="claim_account", expected_generation=generation,
                request_id=uuid.uuid4().hex, consumer_id=client, holder_id="same-login",
                context_id=ctx, context_version=int(time.time() * 1_000_000),
                renewal_challenge=uuid.uuid4().hex)


def submit(host, uid, payload):
    pair = ("qd" + uid, uid)
    child = host.hosts[pair]
    adapter = child.bridge.adapters["oss"]
    now = host.clock()
    data = envelope(child.ledger.binding, "manifest", payload, message_id=uuid.uuid4().hex,
                    created_at=now, expires_at=now + 60)
    codec = Codec(child.ledger.binding)
    adapter.inbound.upload("claim.bin", codec.pack(data))
    adapter.poll(control_intake=True)


def signed_accounts(host, queues, state):
    host.publisher.directory(host.directory_rows())
    directory = InstitutionDirectory(state, host.keys)
    packet = queues[DIRECTORY_PATH].uploaded[-1]
    directory.put(directory.codec.unpack_owned(packet.content))
    return {a["account_uid"]: a for a in directory.catalog()["workbenches"][0]["accounts"]}


def release(host):
    host.active = False
    host._lease.__exit__(None, None, None)


@pytest.mark.asyncio
async def test_claim_persists_per_account_in_authenticated_directory(agent, tmp_path):
    host, queues = collector(agent, tmp_path)
    try:
        ledger = host.hosts["qd11", "11"].ledger
        original = dict(command_id="original", owner_user_id=ledger.binding.owner_user_id,
                        account_uid="11", workbench_id=host.workbench, business_version="2.2",
                        peer_id="34567", op="send_text", kind="send_text", text="synthetic", transport="oss",
                        control_version=1, source_watermark=0, account_epoch=0,
                        content_hash=digest("synthetic"), expires_at=host.clock()+120)
        ledger.execute(original, lambda command: {"status": "unknown", "evidence": "native-result-unavailable"})
        message = Message("qd11", "qidian", Session("qd11", "34567", "private"), "out", "text",
                          "synthetic", int(host.clock()*1000), "qidian_db", ext_msg_id="qd:17", self=True)
        agent.store.ingest(message)
        ctx = uuid.uuid4().hex
        req = claim("xunjia1", ctx)
        submit(host, "11", req)
        rows = signed_accounts(host, queues, tmp_path / "after-first-pick.db")
        own = rows["11"]["claim"]
        assert (own["state"], own["consumer_id"], own["holder_id"]) == ("occupied", "xunjia1", "same-login")
        assert rows["22"]["claim"]["state"] == "free"
        submit(host, "22", claim("xunjia1", uuid.uuid4().hex))
        assert signed_accounts(host, queues, tmp_path / "consumer1.db")["22"]["claim"]["state"] == "free"
        submit(host, "11", claim("xunjia2", uuid.uuid4().hex))
        assert signed_accounts(host, queues, tmp_path / "consumer2.db")["11"]["claim"] == own
        submit(host, "11", req)
        assert signed_accounts(host, queues, tmp_path / "consumer1.db")["11"]["claim"] == own
        submit(host, "22", claim("xunjia2", uuid.uuid4().hex))
        assert signed_accounts(host, queues, tmp_path / "consumer2.db")["22"]["claim"]["consumer_id"] == "xunjia2"
    finally:
        release(host)
    reopened, queues = collector(agent, tmp_path)
    try:
        rows = signed_accounts(reopened, queues, tmp_path / "consumer2.db")
        assert rows["11"]["claim"] == own
        assert rows["22"]["claim"]["consumer_id"] == "xunjia2"
        ledger = reopened.hosts["qd11", "11"].ledger
        with ledger._db() as db:
            assert db.execute("SELECT status FROM rx_command WHERE scope=? AND command_id=?",
                              (ledger.scope, "original")).fetchone()[0] == "unknown"
        assert agent.store.count_messages("qd11") == 1
    finally:
        release(reopened)


@pytest.mark.asyncio
async def test_two_stale_selections_cannot_both_acquire_account(agent, tmp_path):
    host, queues = collector(agent, tmp_path)
    try:
        pair = ("qd11", "11")
        child = host.hosts[pair]
        barrier = threading.Barrier(2)

        def choose(consumer):
            req = claim(consumer, uuid.uuid4().hex)
            barrier.wait(timeout=5)
            host._sync_request(host._lease, pair, child, {"payload": req})

        await asyncio.gather(*(asyncio.to_thread(choose, name) for name in ("xunjia1", "xunjia2")))
        rows = signed_accounts(host, queues, tmp_path / "observer.db")
        own = rows["11"]["claim"]
        assert own["consumer_id"] in ("xunjia1", "xunjia2") and own["generation"] == 1
        assert rows["22"]["claim"]["state"] == "free"
        statuses = []
        for queue in queues.values():
            for pkt in queue.uploaded:
                try:
                    payload = Codec(child.ledger.binding).unpack_owned(pkt.content)["payload"]
                except ValueError:
                    continue
                if payload.get("op") == "account_claim_result":
                    statuses.append(payload["status"])
        assert sorted(statuses) == ["conflict", "granted"]
    finally:
        release(host)


@pytest.mark.asyncio
async def test_only_current_holder_can_free_a_slot(agent, tmp_path):
    host, queues = collector(agent, tmp_path)
    try:
        ctx = uuid.uuid4().hex
        submit(host, "11", claim("xunjia1", ctx))
        directory = tmp_path / "consumer2.db"
        own = signed_accounts(host, queues, directory)["11"]["claim"]
        request = dict(contract=CONTRACT, op="release_account", request_id=uuid.uuid4().hex,
                       consumer_id="xunjia2", holder_id="same-login", context_id=ctx,
                       expected_generation=own["generation"])
        submit(host, "11", request)
        assert signed_accounts(host, queues, directory)["11"]["claim"] == own
        request.update(consumer_id="xunjia1", request_id=uuid.uuid4().hex)
        submit(host, "11", request)
        free = signed_accounts(host, queues, directory)["11"]["claim"]
        assert free["state"] == "free" and free["generation"] > own["generation"]
        submit(host, "11", claim("xunjia2", uuid.uuid4().hex, generation=free["generation"]))
        submit(host, "11", request)
        assert signed_accounts(host, queues, directory)["11"]["claim"]["consumer_id"] == "xunjia2"
    finally:
        release(host)
