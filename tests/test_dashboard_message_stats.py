"""Homepage totals follow the message centre's visible, retained records."""
from fastapi.testclient import TestClient

from qtrade_agent.models import Message, Session


def test_message_stats_follow_scope_epoch_dedup_and_retention(rig3):
    store = rig3.store
    now = rig3.clock.now_ms
    for slot, uid in (("qd01", "170001"), ("qd02", "170002")):
        store.ensure_account(slot, "qidian", state="running", self_uid=uid)
    for token, scope in (("all", ["*"]), ("one", ["qd01"]), ("other", ["qd02"])):
        store.upsert_api_client(app_id=token, name=token, level="read", token=token, allow_accounts=scope)

    def message(slot, index, direction, stamp=now):
        return Message(account_id=slot, channel="qidian", session=Session(slot, "190001", "private"),
                       dir=direction, type="text", text=f"sample-{index}", ts_ms=stamp,
                       source="qidian_db", ext_msg_id=f"qd:{index}", self=direction == "out")

    with TestClient(rig3.agent.create_api()) as client:
        def counts(token):
            response = client.get("/api/v1/stats/messages", headers={"Authorization": "Bearer " + token})
            assert response.status_code == 200
            data = response.json()["data"]
            return data["total"], data["received"], data["sent"]

        assert client.get("/api/v1/stats/messages").status_code == 401
        assert counts("one") == (0, 0, 0)
        messages = [message("qd01", i, "out" if i % 2 else "in") for i in range(501)]
        store.ingest_batch(messages)
        store.ingest(messages[0])
        store.ingest(message("qd02", 801, "in"))
        assert counts("one") == (501, 251, 250)
        assert counts("other") == (1, 1, 0)
        assert counts("all") == (502, 252, 250)

        assert store.observe_qidian_identity("qd01", "170001", "170003")
        assert counts("one") == (0, 0, 0)
        store.ingest(message("qd01", 901, "out"))
        old = now - 45 * 86_400_000
        store.ingest(message("qd01", 902, "in", old), now_ms=old)
        assert counts("all") == (3, 2, 1)
        rig3.agent.maintenance.cleanup_once(now_ms=now, retention_days=30)
        assert counts("one") == (1, 0, 1)
        assert counts("all") == (2, 1, 1)
