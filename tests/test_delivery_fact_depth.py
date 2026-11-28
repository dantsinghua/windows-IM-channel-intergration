import json
import re
from contextlib import closing

import pytest

from qtrade_agent.events import Events
from qtrade_agent.mail.config import MailConfig
from qtrade_agent.models import Message, Session
from qtrade_agent.store import Store


NOW = 1_700_000_000_000


@pytest.fixture
def store():
    with closing(Store(":memory:", clock=lambda: NOW).open()) as database:
        database.ensure_account("qq01", "qq", self_uid="local-user")
        database.delivery_config = MailConfig()
        yield database


def ingest(store, media, ext_id="incoming-1"):
    msg = Message("qq01", "qq", Session("qq01", "room", "group"), "in", "text",
                  "sample", NOW, "onebot", ext_msg_id=ext_id, media=media)
    msg._native_account_uid = "local-user"
    Events(store).ingest_batch([msg], now_ms=NOW)
    return msg.id


def test_deep_media_is_committed_with_its_event_and_obligation(store):
    extension = "leaf"
    for _ in range(540):
        extension = {"child": extension}
    media = [{"state": "pending", "extension": extension}]
    message_id = ingest(store, media)

    row, = store.con.execute("SELECT media_json FROM messages WHERE id=?", (message_id,))
    event, = store.con.execute("SELECT payload_json FROM events_outbox WHERE target='ws'")
    obligation, = store.con.execute("SELECT local_message_id FROM mail_delivery_obligation")
    payload = json.loads(event[0])
    assert payload["id"] == obligation[0] == message_id
    expected = json.dumps(media, sort_keys=True)
    assert json.dumps(json.loads(row[0]), sort_keys=True) == expected
    assert json.dumps(payload["media"], sort_keys=True) == expected


def test_planning_delivery_adds_no_message_row_reads(store):
    def count_message_reads(config, ext_id):
        store.delivery_config = config
        statements = []
        store.con.set_trace_callback(statements.append)
        try:
            message_id = ingest(store, [], ext_id)
        finally:
            store.con.set_trace_callback(None)
        return sum(1 for sql in statements if message_id in sql
                   and re.search(r"^\s*SELECT\b.*?\bFROM\s+messages\b", sql, re.I | re.S))

    unplanned = count_message_reads(None, "no-plan")
    planned = count_message_reads(MailConfig(), "with-plan")
    assert planned <= unplanned
