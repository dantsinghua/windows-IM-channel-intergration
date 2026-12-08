import asyncio
from types import SimpleNamespace

import pytest

from qtrade_agent.models import Command, CommandResult

from .device import Device
from .lab import BODY, Lab, OTHER, PEER, SLOT, UID


@pytest.fixture
async def rig(tmp_path):
    lab = Lab(tmp_path)
    try:
        yield lab, Device(lab)
    finally:
        await lab.close()


async def test_full_send_exact_body_twice_verified_once_and_durable(rig):
    lab, device = rig
    device.connect()
    cmd = lab.command("positive")
    result = await device.send(cmd)
    assert device.taps == [(PEER, BODY)]
    assert device.proofs == [PEER]
    assert result["status"] == "sent" and result["native_id"] == device.native_id
    assert result["executed_at"] == device.native_seconds
    assert lab.ledger.command_for_native(device.native_id, PEER) == cmd["command_id"]
    await lab.reopen()
    device.connect()
    assert (await device.send(cmd))["status"] == "sent"
    assert device.taps == [(PEER, BODY)]


@pytest.mark.parametrize("draft", ["   ", BODY, "合成手工草稿", None],
                         ids=["spaces", "same", "other", "unreadable"])
async def test_existing_draft_is_never_cleared_or_overwritten(rig, draft):
    lab, device = rig
    device.editor = draft if draft is not None else "hidden-value"
    device.readable = draft is not None
    device.connect()
    result = await device.send(lab.command("preserve"))
    assert result["status"] != "sent"
    assert device.taps == [] and device.edit_log == []
    assert device.editor == (draft if draft is not None else "hidden-value")


@pytest.mark.parametrize("interruption", ["revoked", "foreign-edit", "changed-window"])
async def test_only_owned_unsubmitted_draft_may_be_cleaned(rig, interruption):
    lab, device = rig
    cmd = lab.command("draft-loss")
    def interrupt():
        if interruption == "revoked":
            lab.ledger.cancel(cmd)
        elif interruption == "changed-window":
            device.page = "home"
        else:
            device.editor += "编辑"
    device.after_write = interrupt
    device.connect()
    result = await device.send(cmd)
    assert result["status"] != "sent" and device.taps == []
    assert ("write", BODY) in device.edit_log
    if interruption == "revoked":
        assert device.editor == ""
        assert device.edit_log[-1] == ("owned-clear", BODY)
    elif interruption == "changed-window":
        assert device.editor == BODY
    else:
        assert device.editor == BODY + "编辑"


async def test_missing_owned_clear_capability_preserves_residual_and_reports_it(rig):
    lab, device = rig
    cmd = lab.command("residual")
    device.after_write = lambda: lab.ledger.cancel(cmd)
    device.connect(can_clear=False)
    result = await device.send(cmd)
    assert device.editor == BODY and not device.taps
    assert result["status"] != "sent"
    trace_row = lab.store.idem_get(SLOT, cmd["command_id"])
    audit = lab.store.get_command_result(trace_row["trace_id"]) if trace_row else {}
    assert "check_draft" in str((result, audit))


async def test_lost_commit_reply_must_not_clear_a_visually_identical_editor(rig):
    lab, device = rig
    device.reply = False
    device.lost_reply_residual = BODY
    device.connect()
    result = await device.send(lab.command("uncertain-residual"))
    assert result["status"] == "unknown" and device.taps == [(PEER, BODY)]
    assert device.editor == BODY and not device.clear_calls


@pytest.mark.parametrize("edge", ["aba", "no-write-ticket"])
async def test_stale_or_absent_draft_ticket_cannot_clear_even_matching_full_text(rig, edge):
    lab, device = rig
    cmd = lab.command("draft-version")
    def revoke():
        if edge == "aba":
            device.editor = "合成替换"
            device.editor = BODY
        lab.ledger.cancel(cmd)
    device.after_write = revoke
    device.connect(can_write_ticket=edge != "no-write-ticket")
    state = await device.send(cmd)
    assert ("write", BODY) in device.edit_log
    assert state["status"] != "sent" and device.taps == [] and device.editor == BODY
    assert ("owned-clear", BODY) not in device.edit_log


@pytest.mark.parametrize("case", ["no-checked-submit", "missing-native-id", "first-ime-rejected", "lost-after-click"])
async def test_capability_and_native_stage_control_result(rig, case):
    lab, device = rig
    device.emit_id = case != "missing-native-id"
    device.ime_ok = case != "first-ime-rejected"
    device.reply = case != "lost-after-click"
    if case == "no-checked-submit":
        device.shell_result = None
    device.connect(capable=case != "no-checked-submit")
    cmd = lab.command("capability")
    state = await device.send(cmd)
    if case in {"missing-native-id", "lost-after-click"}:
        assert device.taps == [(PEER, BODY)]
        assert state["status"] == "unknown"
        for _ in range(10):
            assert lab.port.native_reconcile(cmd)["status"] == "unknown"
        assert device.taps == [(PEER, BODY)]
    else:
        assert device.taps == []
        assert state["status"] != "sent" and state["evidence"]
        if case == "first-ime-rejected":
            assert state["status"] == "failed"
            assert "ime" in state["evidence"].lower() or "keyboard" in state["evidence"].lower()


async def test_checked_manual_send_without_native_receipt_is_submitted_once(rig):
    lab, device = rig
    device.connect(capable=False)
    cmd = lab.command("manual-first", kind="manual_send", lifetime=300)
    lab.enqueue("command", cmd)
    await lab.host.run_once()
    assert device.taps == [(PEER, BODY)]
    assert device.proofs == [PEER]
    assert lab.receipts("manual-first")[-1][1]["status"] == "unknown"

    # Pre-send out-of-window external message remains unattributed.
    device.native_row(ext="qd:other-device", seconds=device.native_seconds - 20)
    lab.bridge.publish_native(dict(event_id="manual-echo", peer_id=PEER, direction="out", text=BODY,
                                   ext_msg_id="qd:other-device", occurred_at=device.native_seconds - 20))
    for kind in ("query", "command"):
        lab.enqueue(kind, cmd)
        await lab.host.run_once()
    assert device.taps == [(PEER, BODY)]
    assert lab.ledger.command_for_native("qd:other-device", PEER) is None
    assert all(r["status"] == "unknown" and not r.get("native_id") for _, r in lab.receipts("manual-first"))

    # Unique matching AdbMainDb readback within the verified tap window confirms once without resending.
    device.native_row(ext="qd:tapped-first", seconds=int(lab.clock()))
    lab.enqueue("query", cmd)
    await lab.host.run_once()
    assert device.taps == [(PEER, BODY)]
    assert lab.ledger.command_for_native("qd:tapped-first", PEER) == "manual-first"
    assert lab.receipts("manual-first")[-1][1]["status"] == "sent"
    assert lab.receipts("manual-first")[-1][1]["native_id"] == "qd:tapped-first"

    second = lab.command("manual-second", kind="manual_send", lifetime=300)
    lab.enqueue("command", second)
    await lab.host.run_once()
    assert device.taps == [(PEER, BODY), (PEER, BODY)]
    assert lab.receipts("manual-second")[-1][1]["status"] == "unknown"


@pytest.mark.parametrize("guard", ["wrong-recipient", "existing-draft", "revoked", "expired"])
async def test_checked_ui_still_requires_recipient_empty_draft_and_permission(rig, guard):
    lab, device = rig
    device.connect(capable=False)
    cmd = lab.command("guarded-manual", kind="manual_send", lifetime=300)
    if guard == "wrong-recipient":
        device.page, device.choices = "search", [OTHER]
    elif guard == "existing-draft":
        device.editor = "untouched draft"
    elif guard == "revoked":
        device.after_write = lambda: lab.ledger.cancel(cmd)
    else:
        device.after_write = lambda: setattr(lab.clock, "now", cmd["expires_at"] + 1)
    lab.enqueue("command", cmd)
    await lab.host.run_once()
    assert device.taps == []
    assert lab.receipts("guarded-manual")[-1][1]["status"] != "sent"
    if guard in ("wrong-recipient", "existing-draft"):
        assert device.edit_log == []
    if guard == "existing-draft":
        assert device.editor == "untouched draft"


@pytest.mark.parametrize("choices,delay,reorder", [
    ([PEER], 1, False), ([OTHER, PEER], 0, False), ([OTHER, PEER], 1, True),
    ([OTHER], 0, False), ([PEER], 1000, False)])
async def test_native_card_waits_and_relocates_candidates(rig, choices, delay, reorder):
    lab, device = rig
    device.page = "search"
    device.choices, device.card_delay, device.reorder = choices, delay, reorder
    device.connect()
    initial_native_seconds = device.native_seconds
    lab.clock.now += 2  # Start the command after the fixture's initial native timestamp.
    state = await device.send(lab.command("navigation"))
    if PEER in choices and delay < 2:
        assert device.taps == [(PEER, BODY)]
        assert state["status"] == "sent"
        assert state["executed_at"] == device.native_seconds >= initial_native_seconds + 2
        assert device.proofs == []
    else:
        assert device.taps == [] and state["status"] != "sent"


@pytest.mark.parametrize("offset", [0, -20])
async def test_same_text_from_another_device_is_independent_native_fact(rig, offset):
    lab, device = rig
    device.emit_id = device.readback = False
    device.after_write = lambda: device.native_row(ext="qd:other", seconds=device.native_seconds + offset)
    device.connect()
    cmd = lab.command("ambiguous")
    state = await device.send(cmd)
    assert state["status"] == "unknown"
    assert device.taps == [(PEER, BODY)]
    trace = lab.store.idem_get(SLOT, "ambiguous")["trace_id"]
    rows = lab.store.list_messages(SLOT, session_id=SLOT + ":" + PEER)
    assert len([r for r in rows if r["ext_msg_id"] == "qd:other" and r["trace_id"] != trace]) == 1
    assert lab.ledger.command_for_native("qd:other", PEER) is None
    await lab.reopen()
    device.connect()
    assert lab.port.native_reconcile(cmd)["status"] == "unknown"
    assert device.taps == [(PEER, BODY)]


@pytest.mark.parametrize("idem_status", ["SENDING", "DONE", "ABANDONED"])
async def test_late_correlated_readback_repairs_original_trace_only(rig, idem_status):
    lab, device = rig
    device.readback = False
    device.connect()
    cmd = lab.command("later")
    assert (await device.send(cmd))["status"] == "unknown"
    trace = lab.store.idem_get(SLOT, "later")["trace_id"]
    if idem_status == "SENDING":
        # Pre-upgrade durable state after the caller's timeout. Its audit/result
        # belongs to this first attempt even when late native evidence arrives.
        with lab.store.con as db:
            db.execute("UPDATE command_results SET ok=0,code='TIMEOUT',cost_ms=15000 WHERE trace_id=?",
                       (trace,))
    lab.store.idem_finish(account_id=SLOT, key="later", status=idem_status,
                          result_code="TIMEOUT", now_ms=lab.clock.millis())
    original = lab.store.get_command_result(trace)
    assert original and not original["ok"]
    if idem_status == "SENDING":
        assert original["code"] == "TIMEOUT"
    lab.clock.now += 20
    await lab.reopen()
    device.connect()
    device.native_row()
    for _ in range(10):
        state = lab.port.native_reconcile(cmd)
        assert (state["status"], state["native_id"], state["executed_at"]) == (
            "sent", device.native_id, device.native_seconds)
    assert lab.store.idem_get(SLOT, "later")["trace_id"] == trace
    assert lab.store.get_command_result(trace)["code"] == original["code"]
    assert device.taps == [(PEER, BODY)]


async def test_external_same_key_cannot_resume_an_abandoned_native_send(rig):
    lab, device = rig
    device.readback = device.emit_id = False
    device.connect()
    cmd = lab.command("guarded")
    assert (await device.send(cmd))["status"] == "unknown"
    trace = lab.store.idem_get(SLOT, "guarded")["trace_id"]
    lab.store.idem_finish(account_id=SLOT, key="guarded", status="ABANDONED",
                          result_code=None, now_ms=lab.clock.millis())
    from qtrade_agent.models import CommandOrigin
    original_actor = lab.store.get_command(trace)["origin_actor"]
    for actor in ("token:other", original_actor):
        duplicate = Command(SLOT, "send_text", {"session": PEER, "text": BODY}, idempotency_key="guarded",
                            origin=CommandOrigin(actor=actor))
        await lab.bus.submit(duplicate)
    assert device.taps == [(PEER, BODY)]
    assert lab.store.idem_get(SLOT, "guarded")["trace_id"] == trace


async def test_ordinary_qq_onebot_result_survives_qidian_change(rig):
    lab, _ = rig
    lab.store.ensure_account("qq18", "qq", state="running", self_uid="770000001")
    calls = []
    async def send(acct, cmd):
        calls.append(cmd.args["text"])
        from qtrade_agent.models import Message, Session
        lab.store.ingest(Message("qq18", "qq", Session("qq18", PEER, "private"), "out", "text", BODY,
                         lab.clock.millis(), "onebot", ext_msg_id="qq:582", sender_id="770000001", self=True))
        return CommandResult(True, "OK", cmd.trace_id, data={"ext_msg_id": "qq:582"}, source="onebot")
    lab.bus.adapters["qq"] = SimpleNamespace(capabilities={"send_text"}, send=send)
    result = await lab.bus.submit(Command("qq18", "send_text", {"session": PEER, "text": BODY}))
    assert result.ok and result.data["ext_msg_id"] == "qq:582" and calls == [BODY]


async def test_wechat_still_requires_its_own_exact_chatlog_identity(tmp_path):
    from qtrade_agent.models import Message, Session
    lab = Lab(tmp_path, channel="wechat")
    try:
        peer = "synthetic_wx_peer"
        trace = "wx-trace-0001"
        session = Session(lab.slot, peer, "private")
        ts = lab.clock.millis()
        row = lab.store.ingest(Message(lab.slot, "wechat", session, "out", "text", BODY,
                               ts, "chatlog", self=True, state="SENDING", trace_id=trace))
        wrong = Message(lab.slot, "wechat", session, "out", "text", BODY, ts, "chatlog",
                        self=True, ext_msg_id="another-peer:15")
        wrong._native_account_uid = UID
        assert lab.store.bind_wechat_readback(trace, wrong, now_ms=ts+1) is None
        right = Message(lab.slot, "wechat", session, "out", "text", BODY, ts, "chatlog",
                        self=True, ext_msg_id=peer+":15")
        assert lab.store.bind_wechat_readback(trace, right, now_ms=ts+2) is None
        right._native_account_uid = UID
        assert lab.store.bind_wechat_readback(trace, right, now_ms=ts+2) == row.id
        confirmed = lab.store.confirmed_outbound_for_trace(trace)
        assert (confirmed["ext_msg_id"], confirmed["confirmed_by"]) == (peer+":15", "chatlog")
    finally:
        await lab.close()
