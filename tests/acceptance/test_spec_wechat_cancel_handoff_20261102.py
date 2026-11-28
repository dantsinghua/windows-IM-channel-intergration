"""R6-120 Agent cancellation identity and slot CAS; isolated Store/transport."""
from __future__ import annotations

import asyncio
import json

import pytest

from qtrade_agent.accounts import AccountService
from qtrade_agent.adapters.wechat.client import WeChatWinAgent
from qtrade_agent.adapters.wechat.login import WechatLoginFlow
from qtrade_agent.config import AgentConfig
from qtrade_agent.events import Events
from qtrade_agent.store import Store
from qtrade_agent.wechat_slot import WechatSlot
from qtrade_agent.winagent_client import WinAgentClient


@pytest.fixture
def cancellation_stack():
    cfg = AgentConfig()
    clock = lambda: 1_793_563_200_000
    store = Store(":memory:", clock=clock).open()
    store.ensure_pools(quota={"qidian": 2560, "qq": 614, "wechat": 1536},
                       wsl_total_mb=8192, wsl_reserved_mb=1024,
                       windows_total_mb=8192, windows_reserved_mb=1024)
    store.ensure_account("wx91", "wechat", state="logging_in", login_mode="qrcode")
    events = Events(store)
    requests = []

    async def transport(method, url, headers, body, timeout_s):
        requests.append((method, url, json.loads(body or b"{}")))
        return 200, {"content-type": "application/json"}, b'{"cancelled":true,"cleanup_pending":true}'

    client = WeChatWinAgent(WinAgentClient(cfg.winagent, transport=transport,
                                         base_url="http://isolated.test", token="isolated-token"))
    service = AccountService(store=store, events=events, pool=None, runtime=None, vault=None,
                             cfg=cfg, adapters={}, health=None, clock=clock)
    slot = WechatSlot(store=store, events=events, cfg=cfg, client=client, clock=clock)
    service._wechat_slot = slot
    service._wechat_login = WechatLoginFlow(store=store, client=client, slot=slot, cfg=cfg,
                                          transition=service.transition, clock=clock)
    assert slot.claim("wx91", "attempt-old")
    yield service, slot, store, requests
    store.close()


async def test_agent_cancel_forwards_original_attempt_to_winagent_without_logout(cancellation_stack):
    service, slot, store, requests = cancellation_stack
    receipt = await service.login_cancel("wx91", "attempt-old", actor="independent-test")
    cancellations = [entry for entry in requests if entry[1].endswith("/wechat/login/cancel")]
    assert cancellations == [("POST", "http://isolated.test/wa/v1/wechat/login/cancel",
                               {"login_session_id": "attempt-old"})], "Agent released slot without attempt-scoped WinAgent cancellation"
    assert not any(entry[1].endswith("/wechat/logout") for entry in requests)
    assert slot.view().pending == ""
    assert receipt.get("cleanup_pending") is True


async def test_agent_cancel_cas_preserves_new_reservation_created_while_old_task_drains(cancellation_stack):
    service, slot, store, requests = cancellation_stack
    started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def old_flow():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            draining.set()
            await release.wait()
            raise

    old_task = asyncio.create_task(old_flow())
    service.tasks["wx91"] = old_task
    await started.wait()
    cancelling = asyncio.create_task(service.login_cancel("wx91", "attempt-old", actor="independent-test"))
    try:
        await asyncio.wait_for(draining.wait(), 2)
        assert store.wechat_slot_release_pending("wx91") == 1
        assert slot.claim("wx91", "attempt-new")
        release.set()
        await cancelling
        current = slot.view()
        assert (current.pending, current.pending_login_session_id) == ("wx91", "attempt-new"), "old cancel cleared a newer reservation after await"
    finally:
        release.set()
        await asyncio.gather(old_task, cancelling, return_exceptions=True)


async def test_stale_agent_cancel_preserves_current_slot_and_sends_nothing(cancellation_stack):
    service, slot, store, requests = cancellation_stack
    receipt = await service.login_cancel("wx91", "attempt-obsolete", actor="independent-test")
    assert receipt["cancelled"] is False and receipt["stale"] is True
    assert slot.view().pending_login_session_id == "attempt-old"
    assert requests == []


async def test_extension_app_scheduler_automatically_replays_persistent_cancel(tmp_path, monkeypatch):
    from dataclasses import replace
    from qtrade_agent.app import AgentApp
    from qtrade_agent.adapters.wechat.client import WeChatNotReady
    from qtrade_agent.maintenance import FakeDisk
    from qtrade_agent.media import FakeDownloader
    from qtrade_agent.monitor import FakeProcReader
    from qtrade_agent.runtime.backends import FakeAdb, FakeContainers
    from qtrade_agent.runtime.runtime import FakeFs
    from qtrade_agent.vault_client import FakeVault
    from qtrade_agent.webhook import FakeHttp
    from qtrade_agent.winagent_client import FakeWinAgent

    monkeypatch.setenv("XUNJIA_INSTITUTION_CONFIG", str(tmp_path / "absent-config.json"))
    cfg = AgentConfig()
    cfg = replace(cfg, backup=replace(cfg.backup, backup_dir=str(tmp_path / "backups")))
    wire = FakeWinAgent()
    online = False
    cancel_bodies = []
    replayed = asyncio.Event()

    async def transport(method, url, headers, body, timeout_s):
        if url.endswith("/wechat/login/cancel"):
            cancel_bodies.append(json.loads(body))
            if not online:
                raise OSError("isolated pre-ACK disconnect")
            replayed.set()
            return 200, {"content-type": "application/json"}, b'{"cancelled":true,"handoff_acked":true,"cleanup_pending":true}'
        return await wire(method, url, headers, body, timeout_s)

    class FakeAligner:
        async def align(self, now_ms):
            return True

    def make_app():
        return AgentApp(cfg, db_path=str(tmp_path / "agent.db"), data_dir=str(tmp_path / "data"),
                        containers=FakeContainers(), adb=FakeAdb(), fs=FakeFs(), vault=FakeVault(),
                        winagent_transport=transport, winagent_base_url="http://isolated.test", winagent_token="wa-token",
                        http=FakeHttp(), disk=FakeDisk(), downloader=FakeDownloader(), proc_reader=FakeProcReader(),
                        aligner=FakeAligner(), wsl_total_mb=8192).open()

    original = make_app()
    try:
        original.store.ensure_account("wx91", "wechat", state="logging_in", login_mode="qrcode")
        assert original.wechat_slot.claim("wx91", "persisted-attempt")
        try:
            await original.accounts.login_cancel("wx91", "persisted-attempt", actor="independent-test")
        except WeChatNotReady:
            pass
    finally:
        await original.stop()
    online = True
    restored = make_app()
    try:
        intents = restored.store.con.execute("SELECT value_json FROM settings WHERE key LIKE 'wechat.cancel.v1.%'").fetchall()
        assert [json.loads(row[0]) for row in intents] == [{"account_id": "wx91", "login_session_id": "persisted-attempt"}]
        # No helper invocation or synthetic registration: only jobs App.open
        # actually installs are made due through the real scheduler API.
        await restored.start(recover=False)
        before = restored.scheduler.snapshot()
        for name in before:
            restored.scheduler.trigger(name)
        # Observe completed timer rounds; do not invoke the callback/helper.
        async with asyncio.timeout(10):
            while True:
                after = restored.scheduler.snapshot()
                if all(after[name]["runs"] + after[name]["errors"] > row["runs"] + row["errors"]
                       for name, row in before.items()):
                    break
                await asyncio.sleep(0)
        assert replayed.is_set(), "App.open/start installed no runtime scheduler path for persisted WeChat cancellation"
        assert cancel_bodies == [{"login_session_id": "persisted-attempt"}, {"login_session_id": "persisted-attempt"}]
    finally:
        await restored.stop()
