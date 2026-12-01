"""Synthetic Chatlog latency with no real HTTP or clock waits."""
from types import SimpleNamespace

import pytest

from qtrade_winagent import wechat_read_page as page
from qtrade_winagent.errors import TIMEOUT, WaError


WINDOW = "2026-10-01~2026-10-02"
MESSAGE_PATH = "/api/v1/chatlog"
SESSION_PATH = "/api/v1/session"


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=0.0)
    monkeypatch.setattr(page, "time", SimpleNamespace(monotonic=lambda: value.now))
    return value


def read(reader, fetch, *, talker="synthetic-a"):
    return reader.read(fetch, time_range=WINDOW, talker=talker, since_seq=0, limit=20)


def elapse(clock, duration, timeout):
    clock.now += min(duration, timeout)
    if duration > timeout:
        raise WaError(TIMEOUT, "Synthetic request timed out", reason="wechat_read_timeout", retryable=True)


def test_message_page_can_use_more_than_two_seconds(clock):
    def fetch(path, query, *, timeout_s):
        assert path == MESSAGE_PATH
        elapse(clock, 3, timeout_s)
        return [{"talker": query["talker"], "seq": 1}]

    assert [row["seq"] for row in read(page.ResumableReads(), fetch)] == [1]
    assert clock.now == 3


def test_conversation_page_retains_its_two_second_cap(clock):
    def fetch(path, query, *, timeout_s):
        assert path == SESSION_PATH
        elapse(clock, 3, timeout_s)
        return []

    with pytest.raises(WaError, match="Synthetic request timed out") as caught:
        read(page.ResumableReads(), fetch, talker=None)

    assert caught.value.reason == "wechat_read_timeout"
    assert clock.now == 2


def test_message_timeout_at_end_of_productive_slice_resumes_from_saved_page(clock):
    reader = page.ResumableReads()
    attempts = []
    slow_durations = iter([9, 12, 9])

    def fetch(path, query, *, timeout_s):
        if path == SESSION_PATH:
            elapse(clock, 1, timeout_s)
            return [{"userName": "synthetic-a"}, {"userName": "synthetic-b"}]
        talker = query["talker"]
        attempts.append(talker)
        elapse(clock, 1 if talker == "synthetic-a" else next(slow_durations), timeout_s)
        return [{"talker": talker, "seq": 1 if talker == "synthetic-a" else 2}]

    with pytest.raises(WaError) as caught:
        read(reader, fetch, talker=None)

    assert caught.value.reason == "wechat_read_catching_up"
    assert caught.value.retryable
    assert caught.value.extra == {"completed_requests": 2, "cursor_unchanged": True}
    assert clock.now == 10

    with pytest.raises(WaError) as stalled:
        read(reader, fetch, talker=None)
    assert stalled.value.reason == "wechat_read_timeout"
    assert clock.now == 20

    assert [row["seq"] for row in read(reader, fetch, talker=None)] == [1, 2]
    assert attempts == ["synthetic-a", "synthetic-b", "synthetic-b", "synthetic-b"]


def test_message_timeout_with_no_progress_remains_a_read_failure(clock):
    def fetch(path, query, *, timeout_s):
        assert path == MESSAGE_PATH
        elapse(clock, 12, timeout_s)
        return []

    with pytest.raises(WaError, match="Synthetic request timed out") as caught:
        read(page.ResumableReads(), fetch)

    assert caught.value.reason == "wechat_read_timeout"
    assert clock.now == 10
