import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch
from uuid import uuid4

from qtrade_agent.ossbox.claim_wire import claim_reply_path
from relay.gateway_paths import CONTRACT, account_paths
from relay.protocol import Codec, envelope
from server.receiver_ledger import ContextShapeError


async def exercise(agent, keys, auth, wb, uid, req, first_wire, input_wire, client, wait_payload, wires, *, baseline, online_again):
    institution = agent.xunjia_v22_host
    pair = ("qd01", uid)
    account_host = institution.hosts[pair]
    adapter = account_host.bridge.adapters["oss"]
    paths = account_paths(wb, uid)
    original_path = claim_reply_path(keys.institution_id, wb, "qidian", uid, req["consumer_id"])
    binding = keys.binding(wb, uid)
    async def submit(p):
        now, mid = time.time(), uuid4().hex
        raw = Codec(binding).pack(envelope(binding, "manifest", p, message_id=mid, created_at=now, expires_at=now+120))
        await asyncio.to_thread(client(paths["downlink_path"]).upload, mid+".bin", raw)
        return mid
    async def await_consumed(mid):
        async with asyncio.timeout(45):
            while True:
                with adapter.store.db() as db:
                    r = db.execute("SELECT acked FROM tx_message WHERE scope=? AND kind='manifest' AND id=?",
                                   (adapter.store.scope,mid)).fetchone()
                if r and r[0]:
                    return
                await asyncio.sleep(.1)
    async def result_for(p):
        path = claim_reply_path(keys.institution_id, wb, "qidian", uid, p["consumer_id"])
        return await wait_payload(path, uid, lambda out: out.get("request_id")==p["request_id"])
    assert not institution.online(*pair)
    # A byte-identical *transport* retransmission is still deduplicated by
    # the SDK. Only a fresh physical envelope retries the business request.
    await await_consumed(Codec(binding).unpack(input_wire)["message_id"])
    with adapter.store.db() as db:
        boundary = db.execute("SELECT COALESCE(MAX(seq),0) FROM fg_download WHERE scope=?", (adapter.store.scope,)).fetchone()[0]
    await asyncio.to_thread(client(paths["downlink_path"]).upload, "claim.bin", input_wire)
    async with asyncio.timeout(45):
        while True:
            with adapter.store.db() as db:
                same = db.execute("SELECT 1 FROM fg_download WHERE scope=? AND seq>? AND blob=? AND state='STAGED'",
                                  (adapter.store.scope, boundary, input_wire)).fetchone()
            if same: break
            await asyncio.sleep(.1)
    assert await asyncio.to_thread(client(original_path).pending) == 0
    with patch.object(adapter, "publish_manifest", wraps=adapter.publish_manifest) as published:
        if not baseline:
            offline_activation = await submit(dict(contract=CONTRACT, op="activate_context", context_id=req["context_id"],
                                                   context_version=req["context_version"], renewal_challenge=req["renewal_challenge"]))
        mid = await submit(req)
        result = await result_for(req)
        await await_consumed(mid)
        second_wire = wires[original_path][-1]
        if baseline:
            assert result["status"] == "conflict" and result["reason"] == "ACCOUNT_OFFLINE"
        else:
            assert result["status"] == "granted" and result["generation"] == 1
            assert first_wire == second_wire
        assert not any(call.args[0].get("op") == "context_ready" for call in published.call_args_list)
        assert not account_host.online_guard()
        if not baseline:
            with adapter.store.db() as db:
                assert db.execute("SELECT acked FROM tx_message WHERE scope=? AND id=?",
                                  (adapter.store.scope,offline_activation)).fetchone()[0] == 0
    if peer := os.environ.get("QTRADE_TEST_CLAIM_PEER"):
        body = dict(claim=req, workbench=wb, uid=uid, isolated_key=auth.key, isolated_sm4=auth.sm4_key.decode(),
                    first=base64.b64encode(first_wire).decode(), second=base64.b64encode(second_wire).decode(), baseline=baseline)
        out = await asyncio.to_thread(subprocess.run, [sys.executable, "-IB", str(Path(__file__).with_name("peer_claim_acceptance.py")), peer],
                                     input=json.dumps(body), text=True, capture_output=True, timeout=15)
        assert out.returncode == 0, out.stderr
        check = json.loads(out.stdout)
        assert check["state"] == ("conflict" if baseline else "held") and not check["context_ready"]
    if baseline:
        return
    assert institution.publisher.claims.rows()["qidian",uid]["generation"] == 1
    # Mutated copies of the old ID must not acquire a fresh grant (or
    # spuriously send a conflict to the rightful consumer's old request).
    for field, value in (("renewal_challenge",uuid4().hex), ("expected_generation",1),
                         ("context_id",uuid4().hex), ("context_version",req["context_version"]-1),
                         ("holder_id","foreign-holder"), ("consumer_id",uuid4().hex)):
        mid = await submit(dict(req, **{field:value}))
        await await_consumed(mid)
    count = await asyncio.to_thread(client(original_path).pending)
    if count:
        diagnostic = []
        for _ in range(count):
            extra = await asyncio.to_thread(client(original_path).download)
            p = Codec(binding).unpack(extra.content)["payload"]
            diagnostic.append((p.get("op"), p.get("status"), p.get("reason"), extra.content == first_wire))
        raise AssertionError(("unexpected reply after modified requests", diagnostic))
    fresh = dict(req, request_id=uuid4().hex, renewal_challenge=uuid4().hex)
    mid = await submit(fresh)
    failed = await result_for(fresh)
    assert failed["status"] == "conflict" and failed["reason"] == "ACCOUNT_OFFLINE"
    await await_consumed(mid)
    # The signed reply itself expires. A new HTTP envelope cannot extend it.
    request_env = envelope(binding, "manifest", req, message_id=uuid4().hex, created_at=time.time(), expires_at=time.time()+120)
    original_expiry = Codec(binding).unpack(first_wire)["expires_at"]
    with patch.object(institution, "clock", return_value=original_expiry+1):
        try:
            institution._sync_request(institution._lease, pair, account_host, request_env)
        except ContextShapeError as exc:
            assert str(exc) == "ACCOUNT_CLAIM_DECISION_RETIRED"
        else:
            raise AssertionError("expired original grant was replayed")
    assert await asyncio.to_thread(client(original_path).pending) == 0
    await online_again()
    await await_consumed(offline_activation)
    renewed = dict(req, request_id=uuid4().hex, expected_generation=1, renewal_challenge=uuid4().hex)
    await submit(renewed)
    renewed_result = await result_for(renewed)
    assert renewed_result["status"] == "granted" and renewed_result["generation"] == 1
    await await_consumed(await submit(req))
    assert await asyncio.to_thread(client(original_path).pending) == 0
    release = dict(contract=CONTRACT, op="release_account", request_id=uuid4().hex, expected_generation=1,
                   holder_id=req["holder_id"], consumer_id=req["consumer_id"], context_id=req["context_id"])
    await submit(release)
    released = await result_for(release)
    assert released["status"] == "released" and released["generation"] == 2
    await await_consumed(await submit(req))
    assert await asyncio.to_thread(client(original_path).pending) == 0
    assert institution.publisher.claims.rows()["qidian",uid]["consumer_id"] is None
    other = dict(req, request_id=uuid4().hex, consumer_id=uuid4().hex, holder_id="other-seat",
                 expected_generation=2, context_id=uuid4().hex, context_version=req["context_version"]+1,
                 renewal_challenge=uuid4().hex)
    await submit(other)
    selected = await result_for(other)
    assert selected["status"] == "granted" and selected["generation"] == 3
    await await_consumed(await submit(req))
    assert await asyncio.to_thread(client(original_path).pending) == 0
    assert institution.publisher.claims.rows()["qidian",uid]["consumer_id"] == other["consumer_id"]
