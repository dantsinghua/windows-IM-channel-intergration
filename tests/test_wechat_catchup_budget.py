"""A saved WeChat scan checkpoint is progress within the existing retry window."""
from unittest.mock import AsyncMock

import pytest

from qtrade_agent.adapters.wechat import WechatAccountView
from qtrade_agent.adapters.wechat.client import WeChatCallFailed
from tests.conftest import Clock
from tests.test_wechat_rig import make_wechat_rig


def read_error(status, reason):
    return WeChatCallFailed(status, {"error": {"reason": reason}}, "/wa/v1/wechat/read")


@pytest.fixture
def reader(tmp_path):
    rig = make_wechat_rig(tmp_path, clock=Clock(auto_step_ms=0))
    rig.store.set_desired_state("wx01", "running")
    rig.store.cursor_set("wx01", "chatlog_seq:wxid_synthetic", 41)
    try:
        yield rig, WechatAccountView("wx01", "running", "wxid_demo01")
    finally:
        rig.store.close()


async def test_scan_progress_retries_promptly_past_ten_slices_and_commits_only_on_success(reader):
    rig, account = reader
    rig.fake.add_row(talker="wxid_synthetic", content="synthetic", seq=42, ts_ms=rig.clock())
    page = await rig.client.read(since_seq=41)
    rig.client.read = AsyncMock(side_effect=[
        read_error(503, "wechat_read_pagination_unavailable"),
        *[read_error(504, "wechat_read_catching_up") for _ in range(10)],
        page,
    ])

    for completed in range(1, 12):
        assert await rig.poller.poll(account) == 0
        assert rig.client.read.await_count == completed
        assert rig.poller.account_seq(account.id) == 41
        assert rig.store.count_messages(account.id) == 0
        rig.clock.advance(1_000)

    assert await rig.poller.poll(account) == 1
    assert rig.poller.account_seq(account.id) == 42
    assert rig.store.count_messages(account.id) == 1


async def test_saved_checkpoint_does_not_extend_the_600_second_window(reader):
    rig, account = reader
    rig.client.read = AsyncMock(side_effect=read_error(504, "wechat_read_catching_up"))

    await rig.poller.poll(account)
    rig.clock.advance(599_000)
    await rig.poller.poll(account)
    assert rig.client.read.await_count == 2
    rig.clock.advance(1_000)
    await rig.poller.poll(account)

    assert rig.client.read.await_count == 2
    assert rig.poller.degraded_read_failed(account.id)
    assert rig.poller.account_seq(account.id) == 41


async def test_real_errors_still_exhaust_exactly_ten_failures_across_resumable_slices(reader):
    rig, account = reader
    real_errors = [read_error(503, "wechat_read_pagination_unavailable"),
                   read_error(504, "user_handler_timeout"),
                   read_error(503, "wechat_read_catching_up")] * 3
    real_errors.append(read_error(504, "user_handler_timeout"))
    outcomes = [error for failure in real_errors
                for error in (read_error(504, "wechat_read_catching_up"), failure)]
    rig.client.read = AsyncMock(side_effect=[*outcomes, []])

    for completed in range(1, len(outcomes) + 1):
        await rig.poller.poll(account)
        assert rig.client.read.await_count == completed
        assert rig.poller.degraded_read_failed(account.id) is (completed >= 6)
        rig.clock.advance(20_000)
    await rig.poller.poll(account)

    assert rig.client.read.await_count == len(outcomes)
    assert rig.poller.degraded_read_failed(account.id)
    assert rig.poller.account_seq(account.id) == 41
