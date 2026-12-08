"""An existing account can continue from the exact reviewed pair of contexts."""
import hashlib
import json
import uuid

import pytest
from relay.protocol import Codec, digest
from qtrade_agent.ossbox.claim_wire import claim_reply_path
from tests.acceptance.test_collector_account_claim import agent, claim, collector, release, submit


@pytest.mark.asyncio
async def test_reviewed_existing_binding_renews_without_losing_previous_outcome(agent, tmp_path):
    host, queues = collector(agent, tmp_path)
    try:
        child = host.hosts["qd11", "11"]
        current, previous = uuid.uuid4().hex, uuid.uuid4().hex
        child.ledger.activate_context(current, 20)
        original = dict(command_id="unknown-original", owner_user_id=child.ledger.binding.owner_user_id,
                        account_uid="11", workbench_id=host.workbench, context_id=current,
                        business_version="2.2", peer_id="34567", op="send_text", kind="send_text",
                        text="sample", transport="oss", control_version=1, source_watermark=0,
                        account_epoch=0, content_hash=digest("sample"), expires_at=host.clock()+120)
        child.ledger.execute(original, lambda cmd: {"status":"unknown", "evidence":"native-uncertain"})
        req = {**claim("xunjia1", previous), "context_version": 10}
        result_queue = claim_reply_path(host.keys.institution_id, host.workbench, "qidian", "11", "xunjia1")

        def response():
            return Codec(child.ledger.binding).unpack_owned(queues[result_queue].uploaded[-1].content)["payload"]

        submit(host, "11", req)
        assert response()["status"] == "conflict"
        assert child.ledger.account_epoch() == 0

        stamp = lambda value: hashlib.sha256(value.encode()).hexdigest()
        entry = dict(institution_id=host.keys.institution_id, workbench_id=host.workbench, channel="qidian",
                     account_uid="11", consumer_id="xunjia1", holder_id="same-login",
                     previous_context_sha256=stamp(previous), previous_version=10,
                     physical_context_sha256=stamp(current), physical_version=20)
        reviewed = host.root / "account-claim-adoptions.json"
        reviewed.write_text(json.dumps({"version":1, "adoptions":[entry]}))
        reviewed.chmod(0o600)
        req["request_id"] = uuid.uuid4().hex
        submit(host, "11", req)
        assert response()["status"] == "granted"
        assert response()["context_version"] == 21
        assert response()["context_id"] == previous
        acks = [Codec(child.ledger.binding).unpack_owned(item.content)["payload"]
                for item in child.bridge.adapters["oss"].outbound.uploaded]
        assert any(a.get("op") == "context_ready" and a.get("context_id") == previous
                   and a.get("context_version") == 21 and a.get("renewal_challenge") == req["renewal_challenge"]
                   for a in acks)
        with child.ledger._db() as db:
            assert db.execute("SELECT status FROM rx_command WHERE scope=? AND command_id=?",
                              (child.ledger.scope,"unknown-original")).fetchone()[0] == "unknown"
    finally:
        release(host)
