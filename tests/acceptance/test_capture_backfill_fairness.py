"""独立群采补读用例。原生来源和生产者均使用临时数据库，传输只记录本地封包。"""
from contextlib import contextmanager

from qtrade_agent.events import Events
from qtrade_agent.models import Message, Session
from qtrade_agent.ossbox.capture import WechatCaptureProducer
from qtrade_agent.store import Store
from relay.protocol import Binding
from tests.test_wechat_capture_contract_20261027 import Adapter, GROUP, NOW, UID, grant, ready


def emit(store, clock, native_id):
    stamp = int(clock[0] * 1000)
    msg = Message("wx94", "wechat", Session("wx94", GROUP, "group"), "in", "text",
                  "synthetic", stamp, "chatlog", ext_msg_id=native_id, sender_id="fixture-member")
    Events(store).ingest_batch([msg], now_ms=stamp)


@contextmanager
def open_lab(root, clock, *, before_start=None):
    store = Store(str(root / "agent.db"), clock=lambda: int(clock[0] * 1000)).open()
    try:
        store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
        if before_start:
            before_start(store)
        scope = grant()
        adapter = Adapter(Binding(scope.owner_user_id, UID, scope.workbench_id, b"a"*32, b"b"*32,
                                  channel="wechat"))
        producer = WechatCaptureProducer(store=store, grant=scope, adapter=adapter, root=root/"capture",
                                         clock=lambda: clock[0])
        yield store, producer, adapter, scope
    finally:
        store.close()


def requests(producer):
    with producer.db() as db:
        return {ext: (state, error) for ext, state, error in
                db.execute("SELECT ext_msg_id,state,error FROM capture_backfill")}


def facts(adapter):
    return [p["event"]["ext_msg_id"] for p, _ in adapter.published if p["op"] == "capture_fact"]


def test_unresolved_backfill_does_not_starve_proven_history_across_restart(tmp_path):
    clock = [NOW]
    missing, proven = GROUP + ":401", GROUP + ":402"
    with open_lab(tmp_path, clock, before_start=lambda store: emit(store, clock, proven)) as (_, p, a, g):
        ready(p, a, g, clock)
        assert p.status()["facts"] == 0  # 已有原生行在新生产者游标之前，只可由显式补读取回。
        p.request_backfill(GROUP, missing)
        p.tick()
        assert requests(p)[missing][1] == "CAPTURE_BACKFILL_NATIVE_AMBIGUOUS"
        p.request_backfill(GROUP, proven)
    clock[0] += 1
    with open_lab(tmp_path, clock) as (store, p, a, g):
        ready(p, a, g, clock)
        for _ in range(8):
            clock[0] += 1
            p.tick()
        assert requests(p)[proven] == ("staged", None)
        assert requests(p)[missing][0] == "pending"
        assert facts(a) == [proven]
        p.request_backfill(GROUP, proven)
        emit(store, clock, missing)  # 原先缺失的事实稍后到达，旧请求仍可验证。
        for _ in range(8):
            clock[0] += 15
            ready(p, a, g, clock)
            p.tick()
        assert requests(p)[missing] == ("staged", None)
        assert facts(a) == [proven, missing]
    with open_lab(tmp_path, clock) as (_, p, a, g):
        ready(p, a, g, clock)
        p.request_backfill(GROUP, proven)
        p.tick()
        assert p.status()["facts"] == 2 and facts(a) == []


def test_unresolved_backfill_allows_live_fact_with_fresh_lease(tmp_path):
    clock = [NOW]
    with open_lab(tmp_path, clock) as (store, p, a, g):
        p.request_backfill(GROUP, GROUP + ":501")
        p.tick()
        live = GROUP + ":502"
        emit(store, clock, live)
        p.tick()
        assert not p.status()["ready"] and facts(a) == []
        ready(p, a, g, clock)
        p.tick()
        assert p.status()["ready"] and facts(a) == [live]
        assert requests(p)[GROUP + ":501"][0] == "pending"


def test_missing_proof_can_arrive_later_and_repeated_request_is_idempotent(tmp_path):
    clock = [NOW]
    native = GROUP + ":601"
    with open_lab(tmp_path, clock) as (_, p, a, g):
        p.request_backfill(GROUP, native)
        ready(p, a, g, clock)
        assert requests(p)[native][0] == "pending" and not facts(a)
    clock[0] += 30
    with open_lab(tmp_path, clock) as (store, p, a, g):
        emit(store, clock, native)
        ready(p, a, g, clock)
        p.tick()
        assert requests(p)[native] == ("staged", None)
        assert facts(a) == [native]
    with open_lab(tmp_path, clock) as (_, p, a, g):
        p.request_backfill(GROUP, native)
        ready(p, a, g, clock)
        p.tick()
        assert requests(p)[native] == ("staged", None)
        assert p.status()["facts"] == 1 and not facts(a)
