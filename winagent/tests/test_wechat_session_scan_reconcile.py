"""Synthetic multi-page Chatlog scans that change between enumeration passes."""

from collections import Counter
from datetime import datetime

import pytest

from qtrade_winagent import wechat_read_page as page
from qtrade_winagent.errors import WaError


WINDOW = "2026-10-01~2026-10-02"
STAMP = int(datetime(2026, 10, 1, 12).timestamp())


def session(name, *, stamp=STAMP, preview="fixture", nick=None):
    return dict(userName=name, nOrder=stamp, content=preview, nickName=nick or name)


def message(name, seq, *, content="fixture"):
    return dict(talker=name, seq=seq, time=STAMP, content=content)


class Chatlog:
    def __init__(self, before, after, histories, changed_history=()):
        self.before, self.after = before, after
        self.histories = histories
        self.changed_history = dict(changed_history)
        self.enumerations = 0
        self.message_reads = Counter()
        self.on_recheck = None

    def __call__(self, path, query, **kwargs):
        offset, limit = query["offset"], query["limit"]
        if path == "/api/v1/session":
            if offset == 0:
                self.enumerations += 1
                if self.enumerations > 1 and self.on_recheck:
                    self.on_recheck()
            rows = self.before if self.enumerations == 1 else self.after
        else:
            name = query["talker"]
            self.message_reads[name] += 1
            rows = (self.changed_history.get(name, self.histories[name])
                    if self.enumerations > 1 else self.histories[name])
        return rows[offset:offset + limit]


@pytest.fixture
def sessions(monkeypatch):
    monkeypatch.setattr(page, "FETCH_ROWS", 3)
    return [session(name) for name in "abcd"]


def read(source, *, reader=None):
    reader = reader or page.ResumableReads()
    return reader.read(source, time_range=WINDOW, talker=None, since_seq=90, limit=3)


def test_cross_page_reorder_and_renames_preserve_the_validated_prefix(sessions):
    after = [session(name, nick="renamed") for name in "dcab"]
    source = Chatlog(sessions, after, {"a": [message("a", 110)], "b": [message("b", 100)], "c": [], "d": []})

    assert [r["seq"] for r in read(source)] == [100, 110]
    assert source.message_reads == {"a": 1, "b": 1, "c": 1, "d": 1}


@pytest.mark.parametrize("new_stamp", [STAMP, STAMP + 1], ids=["same-second-preview", "activity-time"])
def test_only_changed_session_is_reread_before_advancing_the_global_prefix(sessions, new_stamp):
    after = [sessions[0], session("b", stamp=new_stamp, preview="new preview"), *sessions[2:]]
    original = message("b", 100)
    source = Chatlog(sessions, after, {"a": [message("a", 110)], "b": [original], "c": [], "d": []},
                     {"b": [original, message("b", 105)]})

    assert [(r["talker"], r["seq"]) for r in read(source)] == [("b", 100), ("b", 105), ("a", 110)]
    assert source.message_reads == {"a": 1, "b": 2, "c": 1, "d": 1}


@pytest.mark.parametrize("reread", [[], [message("b", 100, content="changed prefix")]], ids=["missing", "rewritten"])
def test_unsafe_reread_refuses_to_return_a_prefix(sessions, reread):
    after = [sessions[0], session("b", preview="new preview"), *sessions[2:]]
    source = Chatlog(sessions, after, {"a": [message("a", 110)], "b": [message("b", 100)], "c": [], "d": []},
                     {"b": reread})

    with pytest.raises(WaError) as caught:
        read(source)

    assert caught.value.reason == "wechat_read_pagination_unavailable"
    assert source.message_reads["b"] == 2


def test_account_reset_during_session_recheck_refuses_to_return_rows(sessions):
    reader = page.ResumableReads()
    source = Chatlog(sessions, sessions, {"a": [message("a", 110)], "b": [], "c": [], "d": []})
    source.on_recheck = reader.reset

    with pytest.raises(WaError) as caught:
        read(source, reader=reader)

    assert caught.value.reason == "wechat_read_context_changed"


def test_overlapping_session_pages_refuse_to_return_a_prefix(sessions):
    overlap = [*sessions[:3], sessions[1], sessions[3]]
    source = Chatlog(overlap, sessions, {"a": [message("a", 110)], "b": [], "c": [], "d": []})

    with pytest.raises(WaError) as caught:
        read(source)

    assert caught.value.reason == "wechat_read_pagination_unavailable"
    assert not source.message_reads


def test_continuously_changing_session_has_a_bounded_reread_budget(sessions):
    class MovingChatlog(Chatlog):
        def __call__(self, path, query, **kwargs):
            if path == "/api/v1/session" and query["offset"] == 0 and self.enumerations:
                changed = session("b", preview=f"synthetic revision {self.enumerations}")
                self.after = [sessions[0], changed, *sessions[2:]]
            return super().__call__(path, query, **kwargs)

    source = MovingChatlog(sessions, sessions, {"a": [message("a", 110)], "b": [message("b", 100)], "c": [], "d": []})

    with pytest.raises(WaError) as caught:
        read(source)

    assert caught.value.reason == "wechat_read_pagination_unavailable"
    assert source.enumerations <= 4
    assert source.message_reads == {"a": 1, "b": 3, "c": 1, "d": 1}
