"""R6-126 input and recovery contracts using local, synthetic transports."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Event
from types import SimpleNamespace
import tomllib

import pytest

from qtrade_agent.adapters.qq.config import QQAdapterConfig
from qtrade_agent.adapters.qq.onebot import FakeOneBot, OneBotClient
from qtrade_agent.api.routes.settings import _write_agent_toml
from qtrade_agent.bus.bus import Bus
from qtrade_agent.config import AgentConfig, BusConfig
from qtrade_agent.events import Events
from qtrade_agent.mail.backends import MailTransientError
from qtrade_agent.models import Command, CommandResult, Message, Session
from qtrade_agent.store.store import Store
from qtrade_agent.vault_client import VaultUnavailable
from test_mail_common import SECRET, command_mail, make_env


@pytest.mark.parametrize("expire", [False, True])
def test_g2_temporary_vault_error_does_not_finalize_uid_and_uses_original_signature(
    store, clock, tmp_path, monkeypatch, expire,
):
    env = make_env(store, clock, tmp_path=tmp_path)
    vault_available = False

    def resolve_secret(ref):
        if not vault_available:
            raise VaultUnavailable("winagent_offline")
        return SECRET

    monkeypatch.setattr(env.service.ingest, "secret_of", resolve_secret)
    message_id = "<g2@fixture.invalid>"
    uid = env.imap.add(command_mail(req_id="fixture-g2", message_id=message_id,
                                    args={"text": "fixture approved text"}))
    fetched = []
    fetch_raw = env.imap.fetch_raw

    def record_uid(original_uid):
        fetched.append(original_uid)
        return fetch_raw(original_uid)

    monkeypatch.setattr(env.imap, "fetch_raw", record_uid)
    folder = "INBOX"
    env.fetcher.run_once()
    assert env.ms.imap_watermark(env.fetcher.owner, folder)[1] < uid
    initial = env.ms.inbox_by_uid(env.mailbox, folder, env.imap.uidvalidity, uid)
    assert initial is None or (initial["status"] == "RECEIVED" and initial["sig_ok"] != 1)
    assert env.outbox_rows() == []

    if expire:
        clock.advance((env.cfg.inbound.sig_time_tolerance_s + 1) * 1000)
    vault_available = True
    env.fetcher.run_once()
    # The normal cleanup hook can move terminal mail and assign a new UID.
    finally_seen = env.ms.inbox_by_message_id(message_id)
    assert fetched == [uid, uid]
    assert finally_seen is not None
    if initial is not None:
        assert finally_seen["id"] == initial["id"]
    assert finally_seen["status"] == ("EXPIRED" if expire else "ACCEPTED")
    if not expire:
        assert finally_seen["sig_ok"] == 1
    assert env.ms.imap_watermark(env.fetcher.owner, folder)[1] == uid
    assert env.outbox_rows() == []


@pytest.mark.parametrize("operation", ["fetch_size", "fetch_raw"])
def test_f07_original_uid_retried_before_later_message(store, clock, tmp_path, monkeypatch, operation):
    env = make_env(store, clock, tmp_path=tmp_path)
    first = env.imap.add(command_mail(req_id="fixture-f07-first", message_id="<f07-first@fixture.invalid>",
                                     args={"text": "first fixture"}))
    second = env.imap.add(command_mail(req_id="fixture-f07-second", nonce="8f1c0e2a6b4e",
                                      message_id="<f07-second@fixture.invalid>", args={"text": "second fixture"}))
    original = getattr(env.imap, operation)
    calls = []

    def fail_oldest_once(uid):
        calls.append(uid)
        if len(calls) == 1:
            raise MailTransientError("temporary fixture failure")
        return original(uid)

    monkeypatch.setattr(env.imap, operation, fail_oldest_once)
    env.fetcher.run_once()
    assert env.ms.imap_watermark(env.fetcher.owner, "INBOX")[1] < first
    assert calls == [first]
    env.fetcher.run_once()
    assert calls == [first, first, second]
    assert env.ms.imap_watermark(env.fetcher.owner, "INBOX") == (env.imap.uidvalidity, second)
    assert [row["status"] for row in env.inbox_rows()] == ["ACCEPTED", "ACCEPTED"]


@pytest.mark.asyncio
async def test_f05_accepted_mail_is_dispatchable_after_reopening_db_without_reingesting(tmp_path, clock):
    path = str(tmp_path / "agent-fixture.db")
    with closing(Store(path, clock=clock).open()) as initial:
        initial.ensure_account("qd01", "qidian", state="running", self_uid="12345")
        inbox = make_env(initial, clock, tmp_path=tmp_path)
        uid = inbox.imap.add(command_mail(req_id="fixture-f05", args={"text": "queue fixture"}))
        inbox.fetcher.run_once()
        accepted = inbox.ms.inbox_by_uid(inbox.mailbox, "INBOX", inbox.imap.uidvalidity, uid)
        assert accepted["status"] == "ACCEPTED"

    calls = []

    async def submit(command):
        calls.append(command)
        return CommandResult(ok=True, code="DELIVERED", trace_id=command.trace_id,
                             data={"message_id": "synthetic-delivery"}, source="qidian_db")

    with closing(Store(path, clock=clock).open()) as restarted:
        restored = make_env(restarted, clock, tmp_path=tmp_path)
        bus = SimpleNamespace(submit=submit)
        await restored.service.ingest.dispatch(bus)
        await restored.service.ingest.dispatch(bus)
        receipts = [row for row in restored.outbox_rows() if row["kind"] == "receipt"]
        assert len(calls) == len(receipts) == 1
        assert calls[0].idempotency_key == accepted["idempotency_key"]
        assert restored.ms.inbox_get(accepted["id"])["status"] == "DONE"


@pytest.mark.asyncio
async def test_f09_reconnect_callback_gets_echo_and_event_from_existing_receiver():
    transport = FakeOneBot()
    connected = asyncio.Event()
    seen = asyncio.Event()
    reply = asyncio.get_running_loop().create_future()

    async def on_reconnect():
        connected.set()
        try:
            reply.set_result(await client.call_action("get_status", timeout_s=0.4))
        except Exception as error:
            reply.set_exception(error)

    async def on_event(frame):
        if frame.get("post_type") == "message":
            seen.set()

    client = OneBotClient(
        "ws://fixture.invalid", transport=transport, on_event=on_event, on_reconnect=on_reconnect,
        cfg=QQAdapterConfig(reconnect_delay_s=0.01),
    )
    await client.start()
    try:
        transport.drop()
        await asyncio.wait_for(connected.wait(), 2)
        transport.push_event({"post_type": "message"})
        assert (await asyncio.wait_for(reply, 2))["online"] is True
        await asyncio.wait_for(seen.wait(), 2)
    finally:
        await client.close()


def test_f10_saving_settings_keeps_non_target_file_sections(store, tmp_path):
    path = tmp_path / "agent.toml"
    unrelated = (
        'memo = """\n[retention]\n"""\n'
        '[runtime]\napk_url = "https://fixture.invalid/app"\n\n'
        '[api]\nport = 12345\n'
    ).replace("\n", "\r\n").encode()
    old_target = b"[retention]\r\nmessages_days = 29\r\n[retention.old]\r\nvalue = 1\r\n"
    path.write_bytes(unrelated + old_target)

    assert _write_agent_toml(SimpleNamespace(config_path=path, store=store), "retention", {"messages_days": 15})
    result = path.read_bytes()
    assert result.startswith(unrelated)
    assert tomllib.loads(result.decode()) == {
        "memo": "[retention]\n", "runtime": {"apk_url": "https://fixture.invalid/app"},
        "api": {"port": 12345}, "retention": {"messages_days": 15},
    }


def test_f10_invalid_existing_toml_is_left_in_place(store, tmp_path):
    path = tmp_path / "agent.toml"
    source = b"[runtime]\nport = 12345\nport = 12346\n"
    path.write_bytes(source)
    assert not _write_agent_toml(SimpleNamespace(config_path=path, store=store), "retention", {"messages_days": 15})
    assert path.read_bytes() == source


@pytest.mark.asyncio
async def test_f15_read_snapshot_and_online_backup_do_not_wait_for_uncommitted_writer(tmp_path, clock):
    db = Store(str(tmp_path / "source.db"), clock=clock).open()
    account_id = "wx51"
    db.ensure_account(account_id, "wechat", state="running", self_uid="fixture-wal-account")
    waiting = Event()
    unlock = Event()

    def writer():
        with db._tx() as conn:
            conn.execute("UPDATE accounts SET label='uncommitted' WHERE id=?", (account_id,))
            waiting.set()
            assert unlock.wait(7)

    def read_and_backup():
        current = db.read_snapshot(db.get_account_full, account_id)
        with closing(sqlite3.connect(str(tmp_path / "backup.db"))) as dest:
            db.backup_to(dest)
            copied = dest.execute("SELECT label FROM accounts WHERE id=?", (account_id,)).fetchone()[0]
        return current["label"], copied

    before = db.get_account_full(account_id)["label"]
    with ThreadPoolExecutor(max_workers=2) as threads:
        actor = threads.submit(writer)
        try:
            assert await asyncio.wait_for(asyncio.wrap_future(threads.submit(waiting.wait, 2)), 3)
            snapshot = asyncio.wrap_future(threads.submit(read_and_backup))
            assert await asyncio.wait_for(snapshot, 3) == (before, before)
        finally:
            unlock.set()
            actor.result(timeout=3)
            db.close()


def test_f17_qq_family_uses_ext_index_without_account_history_scan(store, clock):
    # Use the same application writes that create the suffix on message-ID reuse.
    def qq_message(body):
        return Message("qq03", "qq", Session("qq03", "fixture-peer", "private"), "in", "text",
                       body, clock(), "onebot", ext_msg_id="fixture-peer:42")

    store.ingest(qq_message("first synthetic"))
    clock.advance(3_600_001)
    second = store.ingest(qq_message("second synthetic"))
    store.ensure_account("qq04", "qq", state="running", self_uid="fixture-qq-other")
    clock.advance(1)
    store.ingest(Message("qq04", "qq", Session("qq04", "fixture-peer", "private"), "in", "text",
                         "other account synthetic", clock(), "onebot", ext_msg_id="fixture-peer:42"))
    statements = []
    store.con.set_trace_callback(statements.append)
    try:
        row = store.latest_qq_family("qq03", "fixture-peer:42")
    finally:
        store.con.set_trace_callback(None)
    assert row["id"] == second.id and row["ext_msg_id"] == "fixture-peer:42#2"
    family_query = next(s for s in statements if s.startswith("SELECT * FROM messages"))
    plan = [r[3] for r in store.con.execute("EXPLAIN QUERY PLAN " + family_query)]
    assert any("ux_messages_ext" in line and "ext_msg_id>?" in line
               and "ext_msg_id<?" in line for line in plan), plan
    assert not any("SCAN messages" in line or "ix_messages_account_ts" in line for line in plan), plan


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["RATE_LIMITED", "NOT_READY"])
async def test_f26_pre_execution_refusal_does_not_poison_the_original_key(store, clock, monkeypatch, refusal):
    entered, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    attempts = []

    async def execute(account, command):
        attempts.append(command.idempotency_key)
        if len(attempts) == 1:
            entered.set()
            await release.wait()
        return CommandResult(ok=True, code="OK", trace_id=command.trace_id)

    adapter = SimpleNamespace(execute=execute, capabilities={"get_state"})

    def new_bus():
        return Bus(store=store, events=Events(store), adapters={"qidian": adapter},
                   cfg=AgentConfig(bus=BusConfig(queue_max_per_account=1)), clock=clock)

    bus = new_bus()
    original = bus._record_command

    def mark_queued(command, *args, **kwargs):
        original(command, *args, **kwargs)
        if command.idempotency_key == "fixture-waiter":
            queued.set()

    monkeypatch.setattr(bus, "_record_command", mark_queued)

    def command(key):
        return Command("qd01", "get_state", {}, idempotency_key=key)

    actors = [asyncio.create_task(bus.submit(command("fixture-active")))]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        actors.append(asyncio.create_task(bus.submit(command("fixture-waiter"))))
        await asyncio.wait_for(queued.wait(), 2)
        if refusal == "RATE_LIMITED":
            key = "fixture-overflow"
            refused = await bus.submit(command(key))
        else:
            key = "fixture-waiter"
            bus.request_stop()
            refused = await asyncio.wait_for(actors[1], 2)
        assert refused.code == refusal
        assert attempts == ["fixture-active"]
        release.set()
        await asyncio.wait_for(asyncio.gather(*actors), 2)
    finally:
        release.set()
        await asyncio.gather(*actors, return_exceptions=True)
        await bus.close()

    restarted = new_bus()
    try:
        result = await restarted.submit(command(key))
        assert result.ok and result.code == "OK"
        before_retry = ["fixture-waiter"] if refusal == "RATE_LIMITED" else []
        assert attempts == ["fixture-active", *before_retry, key]
    finally:
        await restarted.close()
