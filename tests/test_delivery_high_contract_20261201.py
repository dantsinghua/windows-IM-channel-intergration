"""Independent R6-126 gates, using synthetic inputs and an isolated database."""
from __future__ import annotations

import asyncio
from contextlib import closing
import shlex
from threading import Event
from types import SimpleNamespace
import sqlite3

import httpx
import pytest

from qtrade_agent.adapters.qidian.maindb import AdbMainDb, GapStats, MainDbError
from qtrade_agent.adapters.wechat.poll import WechatAccountView, WechatPoller
from qtrade_agent.config import AgentConfig
from qtrade_agent.events import Events
from qtrade_agent.models import Message, Session
from qtrade_agent.store.store import Store
from tests.conftest import make_rig


ACCOUNT = "wx51"
UID = "wxid_delivery_fixture"
TOKEN = "synthetic-r6126-local-admin"


def ensure_account(db, account=ACCOUNT, uid=UID):
    db.ensure_account(account, "wechat", state="running", self_uid=uid)


def message(account=ACCOUNT, *, seq=10, body="purge-fixture-body", kind="text", clock):
    msg = Message(
        account, "wechat", Session(account, "peer", "private"), "in", kind, body,
        clock(), "chatlog", ext_msg_id=f"peer:{seq}",
    )
    msg._native_account_uid = UID if account == ACCOUNT else "wxid_other_fixture"
    return msg


@pytest.fixture
def delivery_rig(tmp_path, clock):
    rig = make_rig(tmp_path, clock=clock)
    ensure_account(rig.store)
    rig.store.upsert_api_client(app_id="fixture-delivery", name="synthetic", level="admin", token=TOKEN)
    yield rig
    rig.store.close()


def local_client(rig):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rig.agent.create_api(), client=("127.0.0.1", 49260)),
        base_url="http://test",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )


async def await_job(rig, response):
    assert response.status_code == 202, response.json()
    job_id = response.json()["job_id"]
    task = rig.agent.jobs.get(job_id)
    if task is not None:
        await asyncio.wait_for(task, 3)
    assert rig.store.job_get(job_id)["state"] == "succeeded"


async def purge_text(rig, client, *, before=None):
    body = {"account_id": ACCOUNT, "mode": "text_only", "confirm": True}
    if before is not None:
        body["before"] = before
    await await_job(rig, await client.post("/api/v1/messages/purge", json=body))


@pytest.mark.asyncio
async def test_f11_purged_text_cannot_return_from_native_replay(delivery_rig, clock):
    rig = delivery_rig
    msg = message(clock=clock)
    rig.agent.events.ingest_batch([msg])
    ensure_account(rig.store, "wx52", "wxid_other_fixture")
    other = message("wx52", body="other-account-fixture", clock=clock)
    rig.agent.events.ingest_batch([other])
    clock.advance(1)
    recent = message(seq=11, body="newer-fixture", clock=clock)
    rig.agent.events.ingest_batch([recent])

    async with local_client(rig) as client:
        await purge_text(rig, client, before=recent.ts_ms)
        assert rig.store.get_message(msg.id)["text"] is None
        assert rig.store.get_message(other.id)["text"] == other.text
        assert rig.store.get_message(recent.id)["text"] == recent.text
        rig.agent.events.ingest_batch([message(clock=clock)])
        data = (await client.get(f"/api/v1/messages/{msg.id}")).json()["data"]

    assert data["text"] is None
    for table, key in (("native_capture_source", "message_id"), ("events_outbox", "json_extract(payload_json,'$.id')")):
        copies = rig.store.con.execute(f"SELECT payload_json FROM {table} WHERE {key}=?", (msg.id,)).fetchall()
        assert copies and all("purge-fixture-body" not in row[0] for row in copies)


@pytest.mark.asyncio
async def test_f11_asr_started_before_purge_cannot_put_text_back(delivery_rig, monkeypatch, clock):
    rig = delivery_rig
    msg = message(clock=clock, kind="voice", body=None)
    msg.media = [{"media_id": 42, "kind": "voice"}]
    rig.agent.events.ingest_batch([msg])
    entered = asyncio.Event()
    release = asyncio.Event()

    async def transcribe(**kwargs):
        entered.set()
        await release.wait()
        return {"text": "late-asr-fixture", "confidence": 0.9}

    monkeypatch.setattr(rig.agent, "asr_backend", SimpleNamespace(transcribe=transcribe), raising=False)
    monkeypatch.setattr(rig.agent.media, "get", lambda media_id: {"status": "ready", "rel_path": "fixture.wav"})
    monkeypatch.setattr(rig.agent.media, "abs_path", lambda rel_path: rel_path)
    async with local_client(rig) as client:
        response = await client.post(f"/api/v1/messages/{msg.id}/asr")
        assert response.status_code == 202, response.json()
        task = next(task for task in asyncio.all_tasks() if task.get_name() == f"asr:{msg.id}")
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await purge_text(rig, client)
        finally:
            release.set()
            await asyncio.wait_for(task, 2)
        row = rig.store.get_message(msg.id)
        assert row["text"] is None and row["asr_text"] is None


@pytest.mark.asyncio
async def test_f11_purging_deleted_account_scrubs_pending_notifications_and_epoch_cursors(delivery_rig, clock):
    rig = delivery_rig
    msg = message(clock=clock)
    rig.agent.events.ingest_batch([msg])
    ensure_account(rig.store, "wx52", "wxid_other_fixture")
    owners = [ACCOUNT, f"{ACCOUNT}:identity:1", f"{ACCOUNT}:identity:2", "wx52:identity:1"]
    with rig.store._tx() as db:
        db.executemany(
            "INSERT INTO cursors(owner,kind,value_int,updated_ms) VALUES (?,'fixture-cursor',10,?)",
            [(owner, clock()) for owner in owners],
        )
        db.execute("""INSERT INTO mail_outbox (
            kind,to_addrs,subject,body_text,body_html,rfc_message_id,ref_message_id,template_version,dedup_key,created_ms
        ) VALUES ('message','recipient@fixture.invalid','purge-fixture-body','purge-fixture-body',
            '<p>purge-fixture-body</p>','<f11@fixture.invalid>',?,'fixture','fixture-f11-mail',?)""", (msg.id, clock()))
        db.execute("UPDATE accounts SET state='stopped',deleted_ms=? WHERE id=?", (clock(), ACCOUNT))

    async with local_client(rig) as client:
        await await_job(rig, await client.post(f"/api/v1/accounts/{ACCOUNT}/purge", json={"confirm": ACCOUNT}))
    assert rig.store.count_messages(ACCOUNT) == 0
    assert [row[0] for row in rig.store.con.execute("SELECT owner FROM cursors WHERE kind='fixture-cursor'")] == [
        "wx52:identity:1"
    ]
    for table, field, where in [
        ("native_capture_source", "payload_json", "message_id"),
        ("events_outbox", "payload_json", "json_extract(payload_json,'$.id')"),
        ("mail_outbox", "subject || body_text || COALESCE(body_html,'')", "ref_message_id"),
    ]:
        assert all("purge-fixture-body" not in row[0] for row in rig.store.con.execute(
            f"SELECT {field} FROM {table} WHERE {where}=?", (msg.id,),
        ))
    pending = rig.store.con.execute("SELECT status FROM mail_outbox WHERE ref_message_id=?", (msg.id,)).fetchone()
    assert pending is None or pending[0] == "DISCARDED"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,enabled,deleted,expected",
    [("running", 0, None, 0), ("stopped", 1, None, 0), ("stopped", 1, 1, 0), ("running", 1, None, 1)],
)
async def test_f15_native_write_waiting_for_transaction_rechecks_account_eligibility(
    store, monkeypatch, clock, state, enabled, deleted, expected,
):
    ensure_account(store)
    events = Events(store)
    msg = message(clock=clock)
    ready = Event()
    release = Event()
    original = store.ingest_delivery_batch

    def paused_commit(*args, **kwargs):
        ready.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "ingest_delivery_batch", paused_commit)
    epoch = store.native_identity(ACCOUNT).get("epoch", 0)
    task = asyncio.create_task(events.ingest_batch_async([msg], native_scope=(ACCOUNT, UID, epoch)))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(ready.wait, 2), 3)
        assert not task.done(), "the worker must remain blocked without holding the event loop"
        with store._tx() as db:
            db.execute(
                "UPDATE accounts SET state=?,enabled=?,deleted_ms=? WHERE id=?", (state, enabled, deleted, ACCOUNT),
            )
        assert store.native_identity(ACCOUNT).get("epoch", 0) == epoch
    finally:
        release.set()
        # Refusal may surface either as an error or as a skipped commit.
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert store.count_messages(ACCOUNT) == expected
    mins, maxs = store.outbox_seq_bounds()
    assert ((mins, maxs) == (None, None)) is (expected == 0)


def incoming(talker, seq, *, text="valid-fixture", stamp):
    return {"talker": talker, "seq": seq, "time": stamp, "type": 1, "content": text}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_seq", [11, 15, 19])
async def test_f08_identifiable_bad_row_isolated_and_good_rows_commit_once(store, clock, bad_seq):
    ensure_account(store)
    rows = [
        incoming("alpha", 10, stamp=clock.now_s),
        incoming("bravo", 14, stamp=clock.now_s),
        incoming("alpha", 20, stamp=clock.now_s),
        incoming("bravo", bad_seq, stamp="invalid-fixture-timestamp"),
    ]

    async def read(**kwargs):
        return sorted(rows, key=lambda row: row["seq"])

    poller = WechatPoller(store=store, events=Events(store), client=SimpleNamespace(read=read),
                          cfg=AgentConfig(), clock=clock)
    account = WechatAccountView(ACCOUNT, "running", UID)
    assert await poller.poll(account) == 3
    assert store.count_messages(ACCOUNT) == 3
    assert [poller.cursor_seq(ACCOUNT, peer) for peer in ("alpha", "bravo")] == [20, max(14, bad_seq)]
    assert await poller.poll(account) == 0
    assert store.count_messages(ACCOUNT) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["unaddressable", "failed-commit"])
async def test_f08_unsafe_batch_preserves_every_session_watermark(store, clock, invalid):
    ensure_account(store)
    rows = [incoming("alpha", 21, stamp=clock.now_s), incoming("bravo", 22, stamp=clock.now_s)]
    if invalid == "unaddressable":
        del rows[1]["seq"]
    else:
        # Fail after the first good row, without a test-only shortcut in the transaction.
        store.con.execute("""CREATE TEMP TRIGGER block_bravo BEFORE INSERT ON messages
            WHEN NEW.ext_msg_id='bravo:22' BEGIN SELECT RAISE(ABORT,'fixture second row'); END""")

    async def read(**kwargs):
        return rows

    poller = WechatPoller(store=store, events=Events(store), client=SimpleNamespace(read=read),
                          cfg=AgentConfig(), clock=clock)
    assert await poller.poll(WechatAccountView(ACCOUNT, "running", UID)) == 0
    assert store.count_messages(ACCOUNT) == 0
    assert [poller.cursor_seq(ACCOUNT, peer) for peer in ("alpha", "bravo")] == [0, 0]


class LocalSqliteAdb(AdbMainDb):
    """Execute production CLI SQL against the synthetic SQLite database."""

    def __init__(self, db):
        super().__init__("fixture-adb", "123", adb="fake-adb")
        self.db = db
        self.calls = 0

    def _shell(self, cmd, *, stdin=None, stdout=None):
        self.calls += 1
        assert "mode=ro" in cmd
        sql = stdin if stdin is not None else shlex.split(cmd)[-1]
        if isinstance(sql, bytes):
            sql = sql.decode()
        pending = ""
        output = []
        for char in sql.rstrip().rstrip(";") + ";":
            pending += char
            if char == ";" and sqlite3.complete_statement(pending):
                try:
                    cursor = self.db.execute(pending)
                except sqlite3.Error as error:
                    if self.db.in_transaction:
                        self.db.rollback()
                    raise MainDbError("schema_mismatch", str(error)) from error
                if cursor.description:
                    output.extend(
                        "|".join("" if value is None else str(value) for value in row)
                        for row in cursor
                    )
                pending = ""
        result = "".join(row + "\n" for row in output)
        if stdout is None:
            return result
        try:
            stdout.write(result)
        except TypeError:
            stdout.write(result.encode())
        return ""


def test_f16_hot_increment_reads_168_tables_in_one_cli_call():
    tables = [f"mr_troop_{index:04x}_New" for index in range(168)]
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        for table in tables:
            conn.execute(f"""CREATE TABLE "{table}" (
                _id INTEGER PRIMARY KEY, issend, time, msgtype, uniseq, senderuin, msgData, extStr, shmsgseq
            )""")
            conn.executemany(
                f'INSERT INTO "{table}" VALUES (?, 0, ?, -1000, ?, ?, ?, ?, ?)',
                [(1, 1700000000, 17, b"peer", b"first", b"r1", 1),
                 (2, 1700000001, 18, b"peer", b"second", b"r2", 2)],
            )
        adb = LocalSqliteAdb(conn)
        requests = {table: (1, 17) for table in tables}
        requests[tables[0]] = (1, 99)
        requests[tables[-1]] = (2, 18)
        result = dict(adb.rows_for_poll(requests))

        assert list(result) == tables
        assert [[row.id for row in rows] for rows in result.values()] == [[1, 2]] + [[2]] * 166 + [[]]
        assert result[tables[0]][1].uniseq == 18
        assert adb.calls == 1, "each hot account round must execute through one read-only CLI invocation"


def test_f16_mixed_reference_schema_retains_body_and_gap_stats():
    tables = ["mr_troop_old_New", "mr_troop_current_New"]
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        for index, table in enumerate(tables):
            extra = ", extStr" if index else ""
            conn.execute(f"""CREATE TABLE "{table}" (
                _id INTEGER PRIMARY KEY, issend, time, msgtype, uniseq, senderuin, msgData, shmsgseq {extra}
            )""")
            tail = (b"reference",) if index else ()
            placeholders = ",".join("?" for _ in range(8 + index))
            conn.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', [
                (1, 0, 1700000000, -1000, 17, b"peer", b"first", 1, *tail),
                (2, 0, 1700000001, -1000, 18, b"peer", b"second", 3, *tail),
            ])
        adb = LocalSqliteAdb(conn)
        rows = dict(adb.rows_for_poll({table: (1, 17) for table in tables}))
        assert [rows[table][0].id for table in tables] == [2, 2]
        assert rows[tables[0]][0].msgdata_hex == b"second".hex().upper()
        assert rows[tables[0]][0].extstr_hex == ""
        assert rows[tables[1]][0].extstr_hex == b"reference".hex().upper()

        before_gap = adb.calls
        assert dict(adb.gap_stats_for_tables(tables, 1700000000)) == dict.fromkeys(
            tables, GapStats(1, 3, 2, 1700000000, 1700000001)
        )
        assert adb.calls - before_gap == 1
