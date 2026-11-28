"""R6-120 W1 protocol RED gates. No production cleanup state machine is faked.

The proposed public control_call() and retry_wechat_cancellations() contracts are
checked inside test bodies, so absent capabilities fail as assertions, not
collection errors. Conductor ruling: existing PipeFrame, positive business IDs,
zero heartbeat, negotiated negative cleanup IDs and same-ID responses.
"""
from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from qtrade_winagent import __version__
from qtrade_winagent.backends import PipeFrame
from qtrade_winagent.db import Db
from qtrade_winagent.errors import WaError
from qtrade_winagent.fakes import FakePipeBackend, FakeWeChat
from qtrade_winagent.pipe import PipeHub, UserAgentLink
from qtrade_winagent.svc import build_app
from qtrade_winagent.user import UserAgent


SID = "S-1-5-21-1111-2222-3333-1001"
OWNER = {"pid": 6101, "created": "2026-11-02T01:00:00+00:00", "session_id": 7,
         "sid": SID, "exe": "c:\\isolated\\qtrade-winagent-user.exe"}
TARGET = {"pid": 6202, "created": "2026-11-02T01:01:00+00:00", "session_id": 7,
          "sid": SID, "exe": "c:\\windows\\system32\\narrator.exe"}
CAPABILITY = "cleanup_ticket_v1"
LEDGER = "wechat.cleanup.v1"


class FakeNative:
    """Process I/O only: identities, handles, terminate and exit observation.

    No ticket, retry, permission, generation, ledger or ACK logic lives here.
    Proposed svc injection: cleanup_native implements these six operations.
    """

    def __init__(self):
        self.processes = {6202: dict(TARGET)}
        self.exited = set()
        self.terminated = []
        self.terminate_observed = asyncio.Event()
        self.exit_on_terminate = False
        self.identity_unknown = False
        self.loop = asyncio.get_running_loop()
        self.open_entered = asyncio.Event()
        self.open_release = threading.Event()
        self.open_release.set()

    def peer_identity(self, conn):
        return dict(conn.peer_process_identity)

    def open_process(self, pid):
        self.loop.call_soon_threadsafe(self.open_entered.set)
        if not self.open_release.wait(5):
            raise TimeoutError("isolated process open barrier was not released")
        if self.identity_unknown:
            raise PermissionError("isolated identity unavailable")
        if pid not in self.processes:
            raise ProcessLookupError(pid)
        return SimpleNamespace(identity=dict(self.processes[pid]), closed=False)

    def identity(self, handle):
        assert not handle.closed
        return dict(handle.identity)

    def terminate(self, handle):
        assert not handle.closed
        self.terminated.append(dict(handle.identity))
        if self.exit_on_terminate:
            self.exited.add(handle.identity["pid"])
        self.loop.call_soon_threadsafe(self.terminate_observed.set)

    def wait_exit(self, handle, timeout_s):
        assert not handle.closed
        return handle.identity["pid"] in self.exited

    def close(self, handle):
        handle.closed = True


class ObservedConn:
    """Transparent in-memory I/O boundary; records frames and close facts."""

    def __init__(self, inner, side, backend):
        self.inner, self.side, self.backend = inner, side, backend
        self.peer_process_identity = dict(backend.owner)

    @property
    def peer_sid(self):
        return self.inner.peer_sid

    async def send(self, frame):
        if self.backend.legacy_peer and frame.method == "HELLO":
            wire = frame.to_wire()
            wire["params"] = {key: value for key, value in frame.params.items() if key != "capabilities"}
            frame = PipeFrame.from_wire(wire)
        self.backend.frames.append((self.side, frame))
        await self.inner.send(frame)
        if self.side == "svc" and frame.id == 0 and frame.ok:
            self.backend.ping_ack.set()

    async def recv(self):
        return await self.inner.recv()

    def inbound_ready(self):
        return self.inner.inbound_ready()

    async def close(self):
        self.backend.closes.append((self.side, self.backend.db.get_setting(LEDGER)))
        await self.inner.close()


class ObservedPipe(FakePipeBackend):
    def __init__(self, db):
        super().__init__()
        self.db = db
        self.owner = dict(OWNER)
        self.legacy_peer = False
        self.frames, self.closes = [], []
        self.ping_ack = asyncio.Event()

    async def serve(self, name, *, allow_sid=None):
        return ObservedConn(await super().serve(name, allow_sid=allow_sid), "svc", self)

    async def connect(self, name, *, peer_sid=None):
        return ObservedConn(await super().connect(name, peer_sid=peer_sid), "user", self)


class OwnedWeChat(FakeWeChat):
    async def narrator_start(self):
        self.narrator_pid = TARGET["pid"]
        return self.narrator_pid

    def narrator_stop_target(self):
        return dict(TARGET) if self.narrator_pid else None


@pytest.fixture
async def ticket_stack(rig, tmp_path):
    pipe, native = ObservedPipe(rig.db), FakeNative()
    cfg = rig.deps.cfg.with_wechat(enabled=True, narrator_ritual="always")
    hub = PipeHub(pipe, cfg.ipc, pipe_name=cfg.api.pipe_user, install_user_sid=SID,
                  version=__version__, audit=rig.deps.audit, clock=rig.clock)
    rig.deps.cfg, rig.deps.hub = cfg, hub
    # Proposed process boundary, not an emulated ticket implementation.
    rig.deps.cleanup_native = native
    app = build_app(rig.deps)
    backend = OwnedWeChat(narrator_unkillable=True)
    user = UserAgent(cfg, pipe=pipe, wsl=rig.wsl, wechat=backend,
                     power=rig.power_backend, session_id="7", user_sid=SID,
                     version=__version__, pid=OWNER["pid"], backup_dir=str(tmp_path / "backup"),
                     clock=rig.clock, session_locked=lambda: False)
    await hub.start()
    await user.start()
    runner = asyncio.create_task(user.run())
    stack = SimpleNamespace(rig=rig, user=user, hub=hub, pipe=pipe, native=native,
                            backend=backend, app=app, db=rig.db, clock=rig.clock)
    yield stack
    native.open_release.set()
    backend.narrator_unkillable = False
    await user.stop()
    await hub.stop()
    await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 3)


def registration(**changes):
    return {"protocol_version": 1, "attempt_id": "attempt-ticket", "account_id": "wx91",
            "kind": "narrator", "generation": 1, "target": dict(TARGET), **changes}


def require_control(stack):
    # Intentionally in the test call phase; absent API is an explicit protocol RED.
    control = getattr(stack.user.link, "control_call", None)
    assert callable(control), "R6-120 missing UserAgentLink.control_call(method, params, *, timeout_s): no reverse ticket RPC"
    assert CAPABILITY in (stack.user.link.welcome or {}).get("capabilities", []), "R6-120 cleanup_ticket_v1 was not negotiated"
    return control


async def control(stack, action, params):
    return await require_control(stack)("wechat.cleanup." + action, params, timeout_s=2.0)


async def registered(stack, **changes):
    receipt = await control(stack, "register", registration(**changes))
    assert receipt["state"] == "ARMED"
    assert receipt["ticket_id"] and receipt["revision"] >= 1
    return receipt


async def result(stack, ticket):
    return await control(stack, "result", {"ticket_id": ticket["ticket_id"]})


async def test_new_peer_negotiates_ticket_capability_before_register(ticket_stack):
    hello = next(frame for side, frame in ticket_stack.pipe.frames if side == "user" and frame.method == "HELLO")
    assert CAPABILITY in hello.params.get("capabilities", []), "R6-120 user HELLO did not offer cleanup_ticket_v1"
    welcome = ticket_stack.user.link.welcome
    assert CAPABILITY in (welcome or {}).get("capabilities", []), "R6-120 missing cleanup_ticket_v1 in real svc/UserAgentLink handshake"
    require_control(ticket_stack)


async def test_legacy_business_rpc_and_zero_id_ping_keep_working(ticket_stack):
    s = ticket_stack
    s.pipe.ping_ack.clear()
    await s.user.link.conn.send(PipeFrame(id=0, method="ping"))
    await asyncio.wait_for(s.pipe.ping_ack.wait(), 2)
    located = await s.hub.call("wechat.locate", {}, timeout_s=2, trace_id=None)
    assert located["installed"] is True and located["version"] == "4.1.12.26"
    assert s.native.terminated == [] and s.db.get_setting(LEDGER) is None


async def test_reverse_request_cannot_settle_same_id_business_response(ticket_stack):
    s = ticket_stack
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_business(params):
        entered.set()
        await release.wait()
        return {"business": "original-result"}

    s.user.link.on("test.blocked", blocked_business)
    pending = asyncio.create_task(s.hub.call("test.blocked", {}, timeout_s=4, trace_id=None))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        original = next(frame for side, frame in s.pipe.frames if side == "svc" and frame.method == "test.blocked")
        # Invalid/unnegotiated control traffic must be rejected or ignored, not
        # mistaken for a response just because its integer ID matches.
        await s.user.link.conn.send(PipeFrame(id=original.id, method="wechat.cleanup.register", params=registration()))
        s.pipe.ping_ack.clear()
        await s.user.link.conn.send(PipeFrame(id=0, method="ping"))
        await asyncio.wait_for(s.pipe.ping_ack.wait(), 2)  # read-loop ordering fence
        release.set()
        outcome = (await asyncio.gather(pending, return_exceptions=True))[0]
        assert outcome == {"business": "original-result"}, f"reverse request consumed business correlation: {outcome!r}"
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


async def test_cleanup_negative_id_roundtrip_does_not_steal_positive_business_result(ticket_stack):
    s = ticket_stack
    require_control(s)
    entered, release = asyncio.Event(), asyncio.Event()

    async def business(params):
        entered.set()
        await release.wait()
        return {"business": "kept"}

    s.user.link.on("test.correlated", business)
    pending = asyncio.create_task(s.hub.call("test.correlated", {}, timeout_s=4, trace_id=None))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        ticket = await registered(s)
        request = next(frame for side, frame in s.pipe.frames
                       if side == "user" and frame.method == "wechat.cleanup.register")
        assert request.id < 0, "reverse cleanup reused the positive business correlation space"
        responses = [frame for side, frame in s.pipe.frames if side == "svc" and frame.id == request.id]
        assert len(responses) == 1 and responses[0].method is None and responses[0].ok is True
        assert responses[0].result["ticket_id"] == ticket["ticket_id"]
        assert not pending.done(), "cleanup response settled the outstanding business request"
        release.set()
        assert await pending == {"business": "kept"}
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


async def test_control_call_refuses_unnegotiated_peer_without_sending_reverse_frames(ticket_stack):
    s = ticket_stack
    require_control(s)
    original_reader = s.hub.holder.reader
    await s.user.link.stop()
    await asyncio.wait_for(asyncio.gather(original_reader, return_exceptions=True), 2)
    s.pipe.legacy_peer = True
    peer = UserAgentLink(s.pipe, s.rig.deps.cfg.ipc, pipe_name=s.rig.deps.cfg.api.pipe_user,
                        session_id="7", user_sid=SID, version=__version__, pid=OWNER["pid"],
                        modules=("wechat",), clock=s.clock)
    peer.on("wechat.module", lambda params: asyncio.sleep(0, result={"enabled": True}))
    welcome = await peer.connect()
    runner = asyncio.create_task(peer.run())
    try:
        assert CAPABILITY not in welcome.get("capabilities", [])
        start_index = len(s.pipe.frames)
        with pytest.raises(WaError):
            await peer.control_call("wechat.cleanup.register", registration(), timeout_s=2)
        assert not any(side == "user" and frame.id < 0 for side, frame in s.pipe.frames[start_index:])
        assert s.db.get_setting(LEDGER) is None and s.native.terminated == []
    finally:
        await peer.stop()
        await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 2)


@pytest.mark.parametrize("method", ["wechat.logout", "wsl.stop", "ping", "wechat.cleanup.execute"])
async def test_reverse_control_method_whitelist_rejects_business_or_arbitrary_methods(ticket_stack, method):
    s = ticket_stack
    reverse = require_control(s)
    before = len(s.pipe.frames)
    with pytest.raises(WaError):
        await reverse(method, {"target": TARGET}, timeout_s=2)
    assert not any(side == "user" and frame.id < 0 for side, frame in s.pipe.frames[before:])
    assert s.db.get_setting(LEDGER) is None and s.native.terminated == []


async def test_register_ack_is_durable_and_does_not_authorize_kill(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    reopened = Db(s.db.path, clock=s.clock).open()
    try:
        ledger = reopened.get_setting(LEDGER)
        assert ledger is not None and ticket["ticket_id"] in json.dumps(ledger)
    finally:
        reopened.close()
    assert s.native.terminated == []
    assert (await result(s, ticket))["state"] == "ARMED"


async def test_lost_register_ack_retransmission_keeps_same_ticket(ticket_stack):
    s = ticket_stack
    first = await registered(s)
    before = s.db.get_setting(LEDGER)
    repeated = await registered(s)
    assert repeated["ticket_id"] == first["ticket_id"]
    assert repeated["revision"] == first["revision"]
    assert s.db.get_setting(LEDGER) == before


@pytest.mark.parametrize("change", [
    {"kind": "wechat-main"},
    {"generation": 0},
    {"attempt_id": ""},
    {"target": {**TARGET, "sid": "S-1-5-21-999-1001"}},
    {"target": {**TARGET, "session_id": 8}},
    {"target": {**TARGET, "created": "reused-pid"}},
    {"target": {key: value for key, value in TARGET.items() if key != "exe"}},
], ids=["main-process", "generation", "missing-attempt", "sid", "session", "pid-reuse", "missing-exe"])
async def test_register_rejects_unowned_or_incomplete_resource(ticket_stack, change):
    s = ticket_stack
    require_control(s)
    before = s.db.get_setting(LEDGER)
    with pytest.raises(WaError):
        await control(s, "register", registration(**change))
    assert s.db.get_setting(LEDGER) == before
    assert s.native.terminated == []


async def test_register_rechecks_trusted_peer_not_claimed_sid(ticket_stack):
    s = ticket_stack
    require_control(s)
    s.hub.holder.conn.peer_process_identity = {**OWNER, "sid": "S-1-5-21-999-1001"}
    with pytest.raises(WaError):
        await control(s, "register", registration(install_sid=SID, owner_process_identity=OWNER))
    assert s.native.terminated == []
    assert s.db.get_setting(LEDGER) is None


async def test_same_ticket_id_cannot_rebind_generation_or_target(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    before = s.db.get_setting(LEDGER)
    with pytest.raises(WaError):
        await control(s, "register", registration(ticket_id=ticket["ticket_id"], generation=2,
                                                  target={**TARGET, "pid": 6203}))
    assert s.db.get_setting(LEDGER) == before
    assert (await result(s, ticket))["state"] == "ARMED"


@pytest.mark.parametrize("action", ["cancel", "handoff"])
async def test_durable_takeover_wakes_cleanup_without_poll_but_ack_is_not_exit(ticket_stack, action):
    s = ticket_stack
    ticket = await registered(s)
    ack = await control(s, action, {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
    assert ack["cleanup_pending"] is True and ack["state"] != "DONE"
    reopened = Db(s.db.path, clock=s.clock).open()
    try:
        assert reopened.get_setting(LEDGER) is not None
    finally:
        reopened.close()
    await asyncio.wait_for(s.native.terminate_observed.wait(), 2)
    # No Agent or user poll was made; terminate success still has no exit proof.
    current = await result(s, ticket)
    assert current["state"] != "DONE" and current["cleanup_pending"] is True


async def test_duplicate_cancel_does_not_renew_authorization_or_attempt_budget(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    request = {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]}
    first = await control(s, "cancel", request)
    await asyncio.wait_for(s.native.terminate_observed.wait(), 2)
    previous = await result(s, ticket)
    s.clock.advance(121_000)
    again = await control(s, "cancel", request)
    assert again["expires_ms"] == first["expires_ms"]
    assert again["attempts"] >= previous["attempts"]
    assert again["attempts"] <= 6
    assert again["state"] == "NEEDS_REVIEW" and again["cleanup_pending"] is True


async def test_cancel_commit_failure_cannot_ack_takeover_or_start_killer(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    before = s.db.get_setting(LEDGER)
    with s.db.tx() as con:
        con.execute("CREATE TRIGGER b2_reject_cleanup BEFORE UPDATE ON settings "
                    "WHEN NEW.key='wechat.cleanup.v1' BEGIN SELECT RAISE(ABORT, 'isolated commit rejected'); END")
        con.execute("CREATE TRIGGER b2_reject_cleanup_insert BEFORE INSERT ON settings "
                    "WHEN NEW.key='wechat.cleanup.v1' BEGIN SELECT RAISE(ABORT, 'isolated commit rejected'); END")
    try:
        with pytest.raises(WaError):
            await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
        assert s.db.get_setting(LEDGER) == before
        assert s.native.terminated == []
    finally:
        with s.db.tx() as con:
            con.execute("DROP TRIGGER b2_reject_cleanup")
            con.execute("DROP TRIGGER b2_reject_cleanup_insert")


async def test_acked_handoff_continues_after_link_disconnect_without_poll(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    s.native.open_entered.clear()
    s.native.open_release.clear()
    try:
        ack = await control(s, "handoff", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
        assert ack["cleanup_pending"] is True
        await asyncio.wait_for(s.native.open_entered.wait(), 2)
        await s.user.link.stop()
        s.native.open_release.set()
        await asyncio.wait_for(s.native.terminate_observed.wait(), 2)
        assert s.native.terminated == [TARGET]
    finally:
        s.native.open_release.set()


async def test_new_holder_cannot_reauthorize_old_ticket_or_replace_owner(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    before = s.db.get_setting(LEDGER)
    original_reader = s.hub.holder.reader
    await s.user.link.stop()  # ordinary disconnect of an ARMED holder is not cancel
    await asyncio.wait_for(asyncio.gather(original_reader, return_exceptions=True), 2)
    s.pipe.owner = {**OWNER, "pid": 6102, "created": "2026-11-02T02:00:00+00:00", "session_id": 8}
    peer = UserAgentLink(s.pipe, s.rig.deps.cfg.ipc, pipe_name=s.rig.deps.cfg.api.pipe_user,
                        session_id="8", user_sid=SID, version=__version__, pid=6102,
                        modules=("wechat",), clock=s.clock)
    peer.on("wechat.module", lambda params: asyncio.sleep(0, result={"enabled": True}))
    await peer.connect()
    runner = asyncio.create_task(peer.run())
    try:
        reverse = getattr(peer, "control_call", None)
        assert callable(reverse), "new holder has no ticket control capability"
        with pytest.raises(WaError):
            await reverse("wechat.cleanup.cancel", {"ticket_id": ticket["ticket_id"],
                                                      "revision": ticket["revision"],
                                                      "owner_process_identity": s.pipe.owner}, timeout_s=2.0)
        assert s.db.get_setting(LEDGER) == before
        assert s.native.terminated == []
    finally:
        await peer.stop()
        await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 2)


async def test_capacity_64_refuses_new_registration_without_evicting_pending(ticket_stack):
    s = ticket_stack
    tickets = []
    for generation in range(1, 65):
        target = {**TARGET, "pid": 6300 + generation}
        s.native.processes[target["pid"]] = target
        tickets.append(await registered(s, generation=generation, target=target))
    extra_target = {**TARGET, "pid": 6365}
    s.native.processes[6365] = extra_target
    with pytest.raises(WaError):
        await registered(s, generation=65, target=extra_target)
    first, last = await result(s, tickets[0]), await result(s, tickets[-1])
    assert first["state"] == last["state"] == "ARMED"
    assert s.native.terminated == []


async def test_unknown_pid_state_is_not_successful_exit(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    s.native.identity_unknown = True
    ack = await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
    current = await result(s, ticket)
    assert ack["cleanup_pending"] is True
    assert current["state"] != "DONE" and current["cleanup_pending"] is True
    assert s.native.terminated == []


async def test_unregistered_orphan_cannot_be_adopted_by_cancel(ticket_stack):
    s = ticket_stack
    require_control(s)
    with pytest.raises(WaError):
        await control(s, "cancel", {"ticket_id": "unknown-orphan", "target": dict(TARGET), "revision": 1})
    assert s.native.terminated == []
    assert s.db.get_setting(LEDGER) is None


async def test_user_stop_retains_link_until_durable_handoff_when_local_cleanup_fails(ticket_stack):
    s = ticket_stack
    await s.user.wechat.login_start(account_id="wx91", login_session_id="attempt-stop")
    assert s.backend.narrator_running()
    await s.user.stop()
    user_closes = [ledger for side, ledger in s.pipe.closes if side == "user"]
    assert not user_closes or all(ledger is not None for ledger in user_closes), "user.stop closed link with live target before any durable svc handoff"
    assert s.user.link.conn is not None or any(
        side == "svc" and frame.ok and isinstance(frame.result, dict)
        and frame.result.get("ticket_id") and frame.result.get("cleanup_pending") is True
        for side, frame in s.pipe.frames
    ), "link closed without a consumer-visible takeover ACK"


async def test_console_status_does_not_execute_ticket_cleanup(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    before = s.db.get_setting(LEDGER)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app), base_url="http://isolated.test",
                                headers={"Authorization": "Bearer console-token-for-tests"}) as client:
        response = await client.get("/wa/v1/wechat/login/status")
    assert response.status_code == 200
    assert s.db.get_setting(LEDGER) == before and s.native.terminated == []
    assert (await result(s, ticket))["state"] == "ARMED"


async def test_cleanup_is_not_exposed_as_http_arbitrary_target(ticket_stack):
    s = ticket_stack
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app), base_url="http://isolated.test",
                                headers={"Authorization": "Bearer agent-token-for-tests"}) as client:
        response = await client.post("/wa/v1/wechat/cleanup/register", json=registration())
    assert response.status_code in (404, 405)
    assert s.native.terminated == []


async def test_agent_failed_cancel_survives_reopen_and_retries_original_attempt(tmp_path, ticket_stack):
    from qtrade_agent.accounts import AccountService
    from qtrade_agent.adapters.wechat.client import WeChatNotReady, WeChatWinAgent
    from qtrade_agent.config import AgentConfig
    from qtrade_agent.events import Events
    from qtrade_agent.store import Store
    from qtrade_agent.wechat_slot import WechatSlot
    from qtrade_agent.winagent_client import WinAgentClient

    cfg, requests = AgentConfig(), []
    available = False
    s = ticket_stack
    await s.user.wechat.login_start(account_id="wx91", login_session_id="attempt-original")

    async def transport(method, url, headers, body, timeout_s):
        requests.append((method, url, json.loads(body or b"{}")))
        if not available:
            raise OSError("isolated link disconnected before ACK")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=s.app)) as client:
            response = await client.request(method, url, headers=headers, content=body)
        return response.status_code, dict(response.headers), response.content

    def assemble(store):
        client = WeChatWinAgent(WinAgentClient(cfg.winagent, transport=transport,
                                             base_url="http://isolated.test", token="agent-token-for-tests"))
        events = Events(store)
        service = AccountService(store=store, events=events, pool=None, runtime=None, vault=None,
                                 cfg=cfg, adapters={}, health=None)
        slot = WechatSlot(store=store, events=events, cfg=cfg, client=client)
        service._wechat_slot = slot
        return service, slot

    path = str(tmp_path / "agent-cancel.db")
    store = Store(path).open()
    try:
        store.ensure_pools(quota={"qidian": 2560, "qq": 614, "wechat": 1536},
                           wsl_total_mb=8192, wsl_reserved_mb=1024,
                           windows_total_mb=8192, windows_reserved_mb=1024)
        store.ensure_account("wx91", "wechat", state="logging_in", login_mode="qrcode")
        service, slot = assemble(store)
        assert slot.claim("wx91", "attempt-original")
        try:
            await service.login_cancel("wx91", "attempt-original", actor="independent-test")
        except WeChatNotReady:
            pass  # Failure may surface; the cancellation intent must still persist.
    finally:
        store.close()
    available = True
    reopened = Store(path).open()
    try:
        restored, slot = assemble(reopened)
        reopened.wechat_slot_release_pending("wx91")
        assert slot.claim("wx91", "attempt-new")
        replay = getattr(restored, "retry_wechat_cancellations", None)
        assert callable(replay), "R6-120 missing durable Agent cancellation recovery entry; current ID-only client cannot replay after reopen"
        await replay(limit=64)
        assert requests == [
            ("POST", "http://isolated.test/wa/v1/wechat/login/cancel", {"login_session_id": "attempt-original"}),
            ("POST", "http://isolated.test/wa/v1/wechat/login/cancel", {"login_session_id": "attempt-original"}),
        ]
        assert slot.view().pending_login_session_id == "attempt-new"
        await replay(limit=64)
        assert len(requests) == 2, "ACKed cancellation replayed again"
    finally:
        reopened.close()


# Remaining R6-120 matrix: append-only relative to the sealed first 33 tests.
async def await_ticket_state(stack, ticket, predicate, *, timeout_s=3):
    """Await real durable commits, not an assumed sleep or emulated worker."""
    changed = asyncio.Event()
    loop = asyncio.get_running_loop()
    stack.db.con.set_trace_callback(lambda sql: loop.call_soon_threadsafe(changed.set)
                                    if sql.strip().upper() == "COMMIT" else None)

    async def observe():
        while True:
            changed.clear()
            current = await result(stack, ticket)
            if predicate(current):
                return current
            await changed.wait()

    try:
        return await asyncio.wait_for(observe(), timeout_s)
    except asyncio.TimeoutError:
        pytest.fail(f"durable cleanup state did not settle: {await result(stack, ticket)!r}")
    finally:
        stack.db.con.set_trace_callback(None)


def install_generational_processes(stack, monkeypatch):
    acquired = []
    current = None

    async def acquire():
        nonlocal current
        current = {**TARGET, "pid": 7100 + len(acquired), "created": f"generation-{len(acquired) + 1}"}
        acquired.append(dict(current))
        stack.native.processes[current["pid"]] = dict(current)
        stack.backend.narrator_pid = current["pid"]
        return current["pid"]

    async def local_stop():
        if current:
            stack.native.processes.pop(current["pid"], None)
        stack.backend.narrator_pid = None
        return True

    monkeypatch.setattr(stack.backend, "narrator_start", acquire)
    monkeypatch.setattr(stack.backend, "narrator_stop_target", lambda: dict(current) if stack.backend.narrator_pid else None)
    monkeypatch.setattr(stack.backend, "narrator_stop", local_stop)
    return acquired


async def test_extension_local_success_archives_armed_ticket(ticket_stack, monkeypatch):
    s = ticket_stack
    acquired = install_generational_processes(s, monkeypatch)
    await s.hub.call("wechat.login.start", {"account_id": "wx91", "login_session_id": "local-done"}, timeout_s=3, trace_id=None)
    ticket = next(frame.result for side, frame in s.pipe.frames if side == "svc" and frame.ok
                  and isinstance(frame.result, dict) and frame.result.get("state") == "ARMED")
    cancelled = await s.hub.call("wechat.login.cancel", {"login_session_id": "local-done"}, timeout_s=3, trace_id=None)
    assert cancelled["cleanup_pending"] is False and len(acquired) == 1
    current = await await_ticket_state(s, ticket, lambda value: value["state"] == "DONE")
    assert current["exit_observed_ms"] is not None
    assert s.native.terminated == [], "locally exited target was killed again"


@pytest.mark.parametrize("authorize", [False, True], ids=["armed", "pending"])
async def test_extension_full_capacity_refuses_before_native_acquisition(ticket_stack, monkeypatch, authorize):
    s = ticket_stack
    for number in range(64):
        target = {**TARGET, "pid": 8000 + number}
        s.native.processes[target["pid"]] = target
        ticket = await registered(s, attempt_id=f"pending-{number}", target=target)
        if authorize:
            await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
    acquired = install_generational_processes(s, monkeypatch)
    with pytest.raises(WaError):
        await s.hub.call("wechat.login.start", {"account_id": "wx91", "login_session_id": "over-capacity"}, timeout_s=3, trace_id=None)
    assert acquired == [], "capacity rejection happened after native resource acquisition"


async def test_extension_65_clean_generations_do_not_exhaust_live_capacity(ticket_stack, monkeypatch):
    s = ticket_stack
    acquired = install_generational_processes(s, monkeypatch)
    completed = 0
    error = None
    for number in range(65):
        attempt = f"clean-generation-{number}"
        try:
            await s.hub.call("wechat.login.start", {"account_id": "wx91", "login_session_id": attempt}, timeout_s=3, trace_id=None)
            receipt = await s.hub.call("wechat.login.cancel", {"login_session_id": attempt}, timeout_s=3, trace_id=None)
            assert receipt["cleanup_pending"] is False
            completed += 1
        except WaError as exc:
            error = exc
            break
    assert completed == 65, f"completed local generations consumed ticket capacity: completed={completed}, error={error!r}"
    assert len(acquired) == 65


async def test_extension_six_scheduled_attempts_exhaust_and_seventh_is_forbidden(ticket_stack):
    s = ticket_stack
    s.clock.auto_step_ms = 0
    ticket = await registered(s)
    ack = await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
    origin = ack["expires_ms"] - 120000
    for attempt, offset in enumerate((0, 1000, 5000, 15000, 30000, 60000), 1):
        s.clock.now_ms = origin + offset
        state = await await_ticket_state(s, ticket, lambda row: row["attempts"] == attempt and row["state"] != "RUNNING")
        assert len(s.native.terminated) == attempt
        assert state["expires_ms"] == origin + 120000
    assert state["state"] == "NEEDS_REVIEW" and state["cleanup_pending"] is True
    # A second admitted ticket is a real worker progress fence: processing it
    # must not give the exhausted old ticket a seventh native execution.
    s.clock.advance(1000)
    await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
    other = {**TARGET, "pid": 9001}
    s.native.processes[9001] = other
    s.native.exit_on_terminate = True
    sentinel = await registered(s, attempt_id="sentinel", target=other)
    await control(s, "cancel", {"ticket_id": sentinel["ticket_id"], "revision": sentinel["revision"]})
    await await_ticket_state(s, sentinel, lambda row: row["state"] == "DONE")
    assert s.native.terminated.count(TARGET) == 6
    assert (await result(s, ticket))["attempts"] == 6


from contextlib import asynccontextmanager


@asynccontextmanager
async def reopened_service(stack, db_path, native):
    """Fresh production Db/svc/PipeHub/UserAgentLink, with fake OS transport."""
    from dataclasses import replace
    from qtrade_winagent.audit import Audit
    db = Db(str(db_path), clock=stack.clock).open()
    pipe = ObservedPipe(db)
    cfg = stack.rig.deps.cfg
    hub = PipeHub(pipe, cfg.ipc, pipe_name=cfg.api.pipe_user, install_user_sid=SID,
                  version=__version__, audit=Audit(db, clock=stack.clock), clock=stack.clock)
    deps = replace(stack.rig.deps, db=db, hub=hub, cleanup_native=native, audit=Audit(db, clock=stack.clock))
    app = build_app(deps)
    link = UserAgentLink(pipe, cfg.ipc, pipe_name=cfg.api.pipe_user, session_id="7", user_sid=SID,
                        version=__version__, pid=OWNER["pid"], modules=("wechat",), clock=stack.clock)

    async def module(params):
        return {"enabled": True}

    link.on("wechat.module", module)
    await hub.start()
    await link.connect()
    runner = asyncio.create_task(link.run())
    restored = SimpleNamespace(user=SimpleNamespace(link=link), hub=hub, db=db, native=native,
                               pipe=pipe, clock=stack.clock, rig=stack.rig, app=app)
    try:
        yield restored
    finally:
        await link.stop()
        await hub.stop()
        await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 3)
        db.close()


async def test_extension_restart_running_keeps_authorization_and_attempt_budget(ticket_stack, tmp_path):
    import sqlite3
    s = ticket_stack
    s.clock.auto_step_ms = 0
    ticket = await registered(s)
    s.native.open_entered.clear()
    s.native.open_release.clear()
    snapshot = tmp_path / "crash-snapshot.db"
    try:
        await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
        await asyncio.wait_for(s.native.open_entered.wait(), 2)
        running = await result(s, ticket)
        assert running["state"] == "RUNNING" and running["attempts"] == 1
        # Copy the actual committed RUNNING image; do not fabricate a ledger.
        dest = sqlite3.connect(snapshot)
        try:
            s.db.con.backup(dest)
        finally:
            dest.close()
    finally:
        s.native.open_release.set()
    await await_ticket_state(s, ticket, lambda row: row["state"] == "PENDING")
    await s.hub.cleanup_manager.close()
    # Recovery runs attempt 2; stay before the original 5s attempt-3 deadline.
    s.clock.advance(500)
    native = FakeNative()
    async with reopened_service(s, snapshot, native) as restored:
        current = await await_ticket_state(restored, ticket, lambda row: row["attempts"] == 2 and row["state"] != "RUNNING")
        assert current["expires_ms"] == running["expires_ms"]
        assert len(native.terminated) == 1
        s.clock.now_ms = running["expires_ms"] + 1
        expired = await control(restored, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
        assert expired["state"] == "NEEDS_REVIEW"
        assert expired["expires_ms"] == running["expires_ms"] and expired["attempts"] == 2


@pytest.mark.parametrize("loss_point", ["before_request", "after_commit"])
async def test_extension_handoff_disconnect_reconnect_reuses_original_ticket(ticket_stack, monkeypatch, loss_point):
    s = ticket_stack
    ticket = await registered(s)
    send = ObservedConn.send
    lost = []

    async def disconnect_once(conn, frame):
        request_loss = loss_point == "before_request" and conn.side == "user" and frame.method == "wechat.cleanup.handoff"
        ack_loss = loss_point == "after_commit" and conn.side == "svc" and frame.id < 0 and frame.ok and isinstance(frame.result, dict) and frame.result.get("state") == "PENDING"
        if not lost and (request_loss or ack_loss):
            lost.append(frame)
            await conn.inner.close()
            raise ConnectionError("isolated dropped cleanup frame")
        return await send(conn, frame)

    monkeypatch.setattr(ObservedConn, "send", disconnect_once)
    reader = s.hub.holder.reader
    with pytest.raises((WaError, ConnectionError)):
        await control(s, "handoff", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
    assert len(lost) == 1
    await asyncio.wait_for(asyncio.gather(reader, return_exceptions=True), 3)
    await s.user.link.connect()
    runner = asyncio.create_task(s.user.link.run())
    try:
        before_retry = await result(s, ticket)
        if loss_point == "before_request":
            assert before_retry["state"] == "ARMED" and s.native.terminated == []
        else:
            assert before_retry["expires_ms"] == lost[0].result["expires_ms"]
        repeated = await control(s, "handoff", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
        assert repeated["ticket_id"] == ticket["ticket_id"]
        if loss_point == "after_commit":
            assert repeated["expires_ms"] == lost[0].result["expires_ms"]
            assert repeated["attempts"] >= before_retry["attempts"]
    finally:
        await s.user.link.stop()
        await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 3)


async def test_extension_authorized_old_holder_work_ignores_new_holder_target(ticket_stack):
    s = ticket_stack
    ticket = await registered(s)
    s.native.open_entered.clear()
    s.native.open_release.clear()
    peer = None
    runner = None
    try:
        await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
        await asyncio.wait_for(s.native.open_entered.wait(), 2)
        reader = s.hub.holder.reader
        await s.user.link.stop()
        await asyncio.wait_for(asyncio.gather(reader, return_exceptions=True), 2)
        s.pipe.owner = {**OWNER, "pid": 6102, "session_id": 8, "created": "new-holder"}
        new_target = {**TARGET, "pid": 6203, "session_id": 8}
        s.native.processes[6203] = new_target
        peer = UserAgentLink(s.pipe, s.rig.deps.cfg.ipc, pipe_name=s.rig.deps.cfg.api.pipe_user,
                            session_id="8", user_sid=SID, version=__version__, pid=6102,
                            modules=("wechat",), clock=s.clock)
        await peer.connect()
        runner = asyncio.create_task(peer.run())
        s.native.open_release.set()
        await asyncio.wait_for(s.native.terminate_observed.wait(), 2)
        assert s.native.terminated == [TARGET]
        assert new_target["pid"] not in s.native.exited
        with pytest.raises(WaError):
            await peer.control_call("wechat.cleanup.cancel", {"ticket_id": ticket["ticket_id"],
                                     "revision": ticket["revision"], "target": new_target}, timeout_s=2)
    finally:
        s.native.open_release.set()
        if peer:
            await peer.stop()
        if runner:
            await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 3)


def fake_native_windows(monkeypatch, *, exits):
    """One fake WinAPI universe shared by real producer and consumer code."""
    import ctypes
    import datetime
    import os
    import sys
    from qtrade_winagent.win import narrator, wechat
    events, handles = [], {}
    owner_time = datetime.datetime(2026, 11, 2, 1, tzinfo=datetime.timezone.utc)
    target_time = datetime.datetime(2026, 11, 2, 3, 4, 5, 123456, tzinfo=datetime.timezone.utc)
    processes = {OWNER["pid"]: (OWNER, owner_time), TARGET["pid"]: (TARGET, target_time)}
    exited = set()

    class Handle:
        def __init__(self, pid):
            self.pid = pid
            self.number = 100 + len(handles)
            self.closed = False
            handles[self.number] = self

        def __int__(self):
            return self.number

        def Close(self):
            assert not self.closed
            events.append(("close", self))
            self.closed = True

    def open_process(access, inherit, pid):
        handle = Handle(OWNER["pid"] if pid == os.getpid() else pid)
        events.append(("open", handle))
        return handle

    def process_id(number):
        handle = handles[number]
        assert not handle.closed
        events.append(("identity", handle))
        return handle.pid

    def image_name(number, flags, buffer, size):
        handle = handles[number]
        buffer.value = processes[handle.pid][0]["exe"].upper()
        return 1

    def terminate(handle, code):
        assert not handle.closed
        events.append(("terminate", handle))
        if exits:
            exited.add(handle.pid)

    def wait(handle, milliseconds):
        assert not handle.closed
        events.append(("wait" if milliseconds else "probe", handle))
        return 0 if handle.pid in exited else 258

    kernel = SimpleNamespace(GetProcessId=process_id, QueryFullProcessImageNameW=image_name)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel, raising=False)
    api = SimpleNamespace(OpenProcess=open_process, TerminateProcess=terminate,
                          GetSystemDirectory=lambda: "C:\\Windows\\System32")
    security = SimpleNamespace(TokenUser=1, TokenSessionId=2,
                               OpenProcessToken=lambda handle, access: SimpleNamespace(pid=handle.pid, Close=lambda: None),
                               GetTokenInformation=lambda token, kind: (SID, 0) if kind == 1 else 7,
                               ConvertSidToStringSid=lambda sid: sid)
    monkeypatch.setitem(sys.modules, "win32api", api)
    monkeypatch.setitem(sys.modules, "win32event", SimpleNamespace(WaitForSingleObject=wait, WAIT_OBJECT_0=0))
    monkeypatch.setitem(sys.modules, "win32security", security)
    monkeypatch.setitem(sys.modules, "win32process", SimpleNamespace(GetProcessTimes=lambda handle: {"CreationTime": processes[handle.pid][1]}))
    shell = SimpleNamespace(ShellExecuteEx=lambda **kwargs: {"hProcess": Handle(TARGET["pid"])})
    monkeypatch.setitem(sys.modules, "win32com", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "win32com.shell", SimpleNamespace(shell=shell, shellcon=SimpleNamespace(SEE_MASK_NOCLOSEPROCESS=64)))
    monkeypatch.setattr(narrator, "scoped_processes", lambda: [])
    monkeypatch.setattr(wechat, "require_windows", lambda *args: None)
    return events


@pytest.mark.parametrize("exits", [True, False], ids=["exit-confirmed", "terminate-without-exit"])
async def test_extension_real_native_producer_consumer_identity_and_same_handle(ticket_stack, tmp_path, monkeypatch, exits):
    from qtrade_winagent.win.wechat import WinWeChat
    from qtrade_winagent.win.cleanup import WinCleanupNative
    events = fake_native_windows(monkeypatch, exits=exits)
    producer = WinWeChat(chatlog_work_dir=str(tmp_path / "isolated-chatlog"), temp_dir=str(tmp_path))
    await producer.narrator_start()
    produced = producer.narrator_stop_target()
    assert produced == {"pid": 6202, "created": "2026-11-02T03:04:05.123456+00:00",
                        "exe": "c:\\windows\\system32\\narrator.exe", "sid": SID, "session_id": 7}
    native = WinCleanupNative(user_exe=OWNER["exe"], chatlog_exe="c:\\isolated\\chatlog.exe")
    async with reopened_service(ticket_stack, tmp_path / "native-chain.db", native) as s:
        ticket = await registered(s, target=produced)
        await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]})
        settled = await await_ticket_state(s, ticket, lambda row: row["attempts"] == 1 and row["state"] != "RUNNING")
        assert settled["state"] == ("DONE" if exits else "PENDING")
        termination_handles = [handle for action, handle in events if action == "terminate"]
        assert len(termination_handles) == 1
        handle = termination_handles[0]
        actions = [action for action, used in events if used is handle]
        assert actions == ["open", "identity", "probe", "terminate", "wait", "close"]


# Reserve/bind review: preserve every earlier byte and add external effects.
async def reserve_ticket(stack, **changes):
    return await control(stack, "register", registration(phase="reserve", target=None, **changes))


def bind_request(reservation, **changes):
    return registration(phase="bind", reservation_id=reservation["ticket_id"],
                        revision=reservation["revision"], **changes)


async def test_reserve_commit_failure_does_not_enter_native_acquisition(ticket_stack, monkeypatch):
    s = ticket_stack
    acquired = install_generational_processes(s, monkeypatch)
    with s.db.tx() as con:
        con.execute("CREATE TRIGGER reserve_write_fail BEFORE INSERT ON settings "
                    "WHEN NEW.key='wechat.cleanup.v1' BEGIN SELECT RAISE(ABORT,'isolated reserve failure'); END")
    try:
        with pytest.raises(WaError):
            await s.hub.call("wechat.login.start", {"account_id": "wx91", "login_session_id": "reserve-write-fails"},
                             timeout_s=3, trace_id=None)
        assert acquired == [], "native acquisition preceded durable reservation"
        assert s.db.get_setting(LEDGER) is None
    finally:
        with s.db.tx() as con:
            con.execute("DROP TRIGGER reserve_write_fail")


async def test_reserve_last_slot_is_atomic_under_concurrent_requests(ticket_stack):
    s = ticket_stack
    for number in range(63):
        await reserve_ticket(s, attempt_id=f"fill-{number}")
    outcomes = await asyncio.gather(reserve_ticket(s, attempt_id="contender-a"),
                                    reserve_ticket(s, attempt_id="contender-b"), return_exceptions=True)
    winners = [value for value in outcomes if isinstance(value, dict)]
    losers = [value for value in outcomes if isinstance(value, WaError)]
    assert len(winners) == len(losers) == 1, f"last slot was not an atomic claim: {outcomes!r}"
    assert losers[0].reason == "cleanup_capacity"
    assert winners[0]["state"] == "RESERVED" and s.native.terminated == []


async def test_reserve_unused_after_crash_can_close_and_reuse_capacity(ticket_stack, tmp_path):
    import sqlite3
    s = ticket_stack
    for number in range(63):
        await reserve_ticket(s, attempt_id=f"retained-{number}")
    unused = await reserve_ticket(s, attempt_id="never-entered-native")
    snapshot = tmp_path / "reserved-crash.db"
    dest = sqlite3.connect(snapshot)
    try:
        s.db.con.backup(dest)
    finally:
        dest.close()
    async with reopened_service(s, snapshot, FakeNative()) as restored:
        current = await result(restored, unused)
        assert current["state"] == "RESERVED", "restart must not invent acquisition/exit proof"
        closed = await control(restored, "cancel", {"ticket_id": unused["ticket_id"], "revision": unused["revision"],
                                                      "local_complete": True, "acquire_closed": True})
        assert closed["state"] == "DONE"
        replacement = await reserve_ticket(restored, attempt_id="replacement")
        assert replacement["state"] == "RESERVED"
        assert restored.native.terminated == []


async def test_reserve_cancel_during_ack_wait_releases_only_unstarted_acquisition(ticket_stack, monkeypatch):
    s = ticket_stack
    acquired = install_generational_processes(s, monkeypatch)
    held, release = asyncio.Event(), asyncio.Event()
    receipt = []
    original_send = ObservedConn.send

    async def hold_first_reserve_ack(conn, frame):
        if conn.side == "svc" and frame.ok and isinstance(frame.result, dict) and frame.result.get("state") == "RESERVED" and not receipt:
            receipt.append(frame.result)
            held.set()
            await release.wait()
        return await original_send(conn, frame)

    monkeypatch.setattr(ObservedConn, "send", hold_first_reserve_ack)
    start = asyncio.create_task(s.user.wechat.login_start(account_id="wx91", login_session_id="cancel-before-acquire"))
    try:
        await asyncio.wait_for(held.wait(), 2)
        await s.user.wechat.login_cancel(login_session_id="cancel-before-acquire")
        completed = await await_ticket_state(s, receipt[0], lambda row: row["state"] == "DONE")
        assert completed["cleanup_pending"] is False
        assert acquired == []
    finally:
        release.set()
        await asyncio.gather(start, return_exceptions=True)


async def test_reserve_unknown_late_acquisition_is_not_declared_empty(ticket_stack, monkeypatch):
    s = ticket_stack

    async def uncertain_launch():
        s.native.processes[6202] = dict(TARGET)
        raise OSError("isolated launch lost its return identity")

    monkeypatch.setattr(s.backend, "narrator_start", uncertain_launch)
    monkeypatch.setattr(s.backend, "narrator_stop_target", lambda: None)
    with pytest.raises(WaError):
        await s.user.wechat.login_start(account_id="wx91", login_session_id="unknown-acquisition")
    reserved = next(frame.result for side, frame in s.pipe.frames if side == "svc" and frame.ok
                    and isinstance(frame.result, dict) and frame.result.get("state") == "RESERVED")
    assert s.user.wechat.login_status()["cleanup_pending"] is True
    assert (await result(s, reserved))["state"] == "RESERVED"
    assert s.native.terminated == []


@pytest.mark.parametrize("change", [
    {"account_id": "wx92"}, {"attempt_id": "another-attempt"}, {"generation": 2},
    {"revision": 0}, {"target": {**TARGET, "sid": "other-sid"}},
    {"target": {**TARGET, "created": "reused-pid"}},
], ids=["account", "attempt", "generation", "revision", "sid", "pid-reuse"])
async def test_reserve_bind_rejects_wrong_binding_without_consuming_claim(ticket_stack, change):
    s = ticket_stack
    reserved = await reserve_ticket(s)
    params = bind_request(reserved)
    params.update(change)
    with pytest.raises(WaError):
        await control(s, "register", params)
    assert (await result(s, reserved))["state"] == "RESERVED"
    bound = await control(s, "register", bind_request(reserved))
    assert bound["state"] == "ARMED" and s.native.terminated == []


async def test_reserve_bind_commit_failure_retains_exact_reservation(ticket_stack):
    s = ticket_stack
    reserved = await reserve_ticket(s)
    before = s.db.get_setting(LEDGER)
    with s.db.tx() as con:
        con.execute("CREATE TRIGGER bind_write_fail BEFORE UPDATE ON settings "
                    "WHEN NEW.key='wechat.cleanup.v1' BEGIN SELECT RAISE(ABORT,'isolated bind failure'); END")
    try:
        with pytest.raises(WaError):
            await control(s, "register", bind_request(reserved))
        assert s.db.get_setting(LEDGER) == before
        assert s.native.terminated == []
    finally:
        with s.db.tx() as con:
            con.execute("DROP TRIGGER bind_write_fail")
    assert (await control(s, "register", bind_request(reserved)))["state"] == "ARMED"


async def test_reserve_bind_replay_is_idempotent_and_cannot_replace_target(ticket_stack):
    s = ticket_stack
    reserved = await reserve_ticket(s)
    first = await control(s, "register", bind_request(reserved))
    repeated = await control(s, "register", bind_request(reserved))
    assert repeated == first
    assert (await reserve_ticket(s))["ticket_id"] == first["ticket_id"]
    other = {**TARGET, "pid": 6203}
    s.native.processes[6203] = other
    with pytest.raises(WaError):
        await control(s, "register", bind_request(reserved, target=other))
    assert (await result(s, first))["state"] == "ARMED"
    assert s.native.terminated == []


@pytest.mark.parametrize("fact", ["alive", "unknown", "reused", "exited", "absent"])
async def test_reserve_local_completion_archives_only_confirmed_original_exit(ticket_stack, fact):
    s = ticket_stack
    reserved = await reserve_ticket(s)
    ticket = await control(s, "register", bind_request(reserved))
    if fact == "unknown":
        s.native.identity_unknown = True
    elif fact == "reused":
        s.native.processes[6202] = {**TARGET, "created": "replacement-created"}
    elif fact == "exited":
        s.native.exited.add(6202)
    elif fact == "absent":
        del s.native.processes[6202]
    response = await control(s, "cancel", {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"],
                                            "local_complete": True})
    assert response["state"] == ("DONE" if fact in ("exited", "absent") else "ARMED")
    assert response["expires_ms"] is None and response["attempts"] == 0
    assert s.native.terminated == []


@pytest.mark.parametrize("phase", ["reserve", "bind"])
async def test_reserve_bind_lost_ack_reconnect_replays_without_false_completion(ticket_stack, monkeypatch, phase):
    s = ticket_stack
    reserved = await reserve_ticket(s) if phase == "bind" else None
    params = bind_request(reserved) if reserved else registration(phase="reserve", target=None)
    expected_state = "ARMED" if phase == "bind" else "RESERVED"
    original_send = ObservedConn.send
    lost = []

    async def lose_ack(conn, frame):
        if not lost and conn.side == "svc" and frame.id < 0 and frame.ok and isinstance(frame.result, dict) and frame.result.get("state") == expected_state:
            lost.append(frame.result)
            await conn.inner.close()
            raise ConnectionError("isolated lost registration ACK")
        return await original_send(conn, frame)

    monkeypatch.setattr(ObservedConn, "send", lose_ack)
    reader = s.hub.holder.reader
    with pytest.raises((WaError, ConnectionError)):
        await control(s, "register", params)
    await asyncio.wait_for(asyncio.gather(reader, return_exceptions=True), 3)
    await s.user.link.connect()
    runner = asyncio.create_task(s.user.link.run())
    try:
        replayed = await control(s, "register", params)
        assert replayed == lost[0]
        assert replayed["state"] == expected_state and replayed["cleanup_pending"] is True
        assert s.native.terminated == []
        if phase == "reserve":
            with pytest.raises(WaError):
                await control(s, "cancel", {"ticket_id": replayed["ticket_id"], "revision": replayed["revision"],
                                              "local_complete": True, "acquire_closed": False})
        else:
            unchanged = await control(s, "cancel", {"ticket_id": replayed["ticket_id"], "revision": replayed["revision"],
                                                      "local_complete": True})
            assert unchanged["state"] == "ARMED", "lost ACK is not evidence of process exit"
    finally:
        await s.user.link.stop()
        await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 3)


async def test_reserve_closed_replay_does_not_authorize_new_native_acquisition(ticket_stack, monkeypatch):
    s = ticket_stack
    reserved = await reserve_ticket(s, attempt_id="closed-before-acquire")
    await control(s, "cancel", {"ticket_id": reserved["ticket_id"], "revision": reserved["revision"],
                                "local_complete": True, "acquire_closed": True})
    acquired = install_generational_processes(s, monkeypatch)
    with pytest.raises(WaError):
        await s.hub.call("wechat.login.start", {"account_id": "wx91", "login_session_id": "closed-before-acquire"},
                         timeout_s=3, trace_id=None)
    assert acquired == []
    assert (await result(s, reserved))["state"] == "DONE"


async def test_reserve_bind_write_failure_after_native_keeps_target_for_recovery(ticket_stack, monkeypatch):
    s = ticket_stack
    s.native.exit_on_terminate = True
    bind_requests, failures = [], []
    original_send = ObservedConn.send
    with s.db.tx() as con:
        con.execute("CREATE TRIGGER pipeline_bind_fail BEFORE UPDATE ON settings "
                    "WHEN NEW.key='wechat.cleanup.v1' AND EXISTS "
                    "(SELECT 1 FROM json_tree(NEW.value_json) WHERE key='state' AND value='ARMED') "
                    "BEGIN SELECT RAISE(ABORT,'isolated pipeline bind failure'); END")

    async def recover_storage_after_bind_error(conn, frame):
        if conn.side == "user" and frame.method == "wechat.cleanup.register" and frame.params.get("phase") == "bind":
            bind_requests.append(frame)
        if conn.side == "svc" and frame.ok is False and any(request.id == frame.id for request in bind_requests) and not failures:
            failures.append(frame)
            with s.db.tx() as con:
                con.execute("DROP TRIGGER pipeline_bind_fail")
        return await original_send(conn, frame)

    monkeypatch.setattr(ObservedConn, "send", recover_storage_after_bind_error)
    try:
        with pytest.raises(WaError):
            await s.hub.call("wechat.login.start", {"account_id": "wx91", "login_session_id": "bind-store-fails"},
                             timeout_s=3, trace_id=None)
        assert len(failures) == 1 and s.backend.narrator_running()
        assert s.user.wechat.login_status()["cleanup_pending"] is True
        cancelled = await s.hub.call("wechat.login.cancel", {"login_session_id": "bind-store-fails"},
                                     timeout_s=3, trace_id=None)
        assert cancelled["handoff_acked"] is True
        assert len(bind_requests) >= 2
        assert all(frame.params["target"] == TARGET for frame in bind_requests)
        bound = next(frame.result for side, frame in s.pipe.frames if side == "svc" and frame.ok
                     and isinstance(frame.result, dict) and frame.result.get("state") == "ARMED")
        await await_ticket_state(s, bound, lambda row: row["state"] == "DONE")
        assert s.native.terminated == [TARGET]
    finally:
        with s.db.tx() as con:
            con.execute("DROP TRIGGER IF EXISTS pipeline_bind_fail")
