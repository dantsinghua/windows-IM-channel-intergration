"""Isolated regressions for the 2026-11-29 release review."""

import asyncio
import json
import sqlite3
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from qtrade_agent.adapters.base import Account
from qtrade_agent.adapters.qq.onebot import FakeOneBot, WebsocketsTransport
from qtrade_agent.adapters.qq.sessions import QQSession
from qtrade_agent.app import AgentApp
from qtrade_agent.config import AgentConfig
from qtrade_agent.main import _stop_until_complete
from qtrade_agent.ossbox.collector_settings import (
    SETTINGS_KEY, CollectorReportingSettings, OssboxSettingsError,
)
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from qtrade_agent.runtime.adb_backend import FakeAdb
from qtrade_agent.runtime.backends import FakeContainers
from qtrade_agent.store.store import Store
from qtrade_agent.vault_client import FakeVault, VaultUnavailable, WinAgentVault
from qtrade_agent.winagent_client import WinAgentUnavailable


async def reject_transport(*args, **kwargs):
    raise AssertionError("unexpected WinAgent request")


def make_agent(root, *, transport=reject_transport, mail=False):
    cfg = AgentConfig.from_toml_dict({"mail": {"enabled": mail}, "runtime": {"accounts_dir": str(root / "accounts")}})
    return AgentApp(cfg, db_path=str(root / "agent.sqlite"), data_dir=str(root),
                    adb=FakeAdb(), containers=FakeContainers(), vault=FakeVault(),
                    winagent_transport=transport, winagent_base_url="http://127.0.0.1:1",
                    winagent_token="fixture-only").open()


@pytest.mark.asyncio
@pytest.mark.parametrize("job_name,operation", [
    ("mail_inbound", "fetch_once"), ("mail_outbound", "send_once"),
    ("mail_confirm_reaper", "reap_confirms"),
])
async def test_scheduler_timeout_cannot_close_store_before_mail_thread_exits(tmp_path, monkeypatch, job_name, operation):
    app = make_agent(tmp_path, mail=True)
    job = app.scheduler.jobs[job_name]
    job.timeout_s = 0.03
    app.scheduler.jobs = {job_name: job}
    loop = asyncio.get_running_loop()
    started, ended, release = asyncio.Event(), asyncio.Event(), threading.Event()
    database_reads = []

    def blocked():
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(5)
            database_reads.append(app.store.con.execute("SELECT 1").fetchone()[0])
        finally:
            loop.call_soon_threadsafe(ended.set)

    monkeypatch.setattr(app.mail, operation, blocked)
    try:
        await app.start(recover=False)
        app.scheduler.trigger(job_name)
        await asyncio.wait_for(started.wait(), 2)
        report = await app.stop(wait_s=0.17)
        assert report["phase"] == "DRAINING" and not report["quiescent"], report
        assert app.store.con.execute("SELECT 1").fetchone()[0] == 1
    finally:
        release.set()
        if started.is_set():
            await asyncio.wait_for(ended.wait(), 2)
        complete = await app.stop(wait_s=2)
    assert complete["phase"] == "STOPPED"
    assert database_reads == [1]


@pytest.mark.asyncio
async def test_qq_stop_continues_after_failure_and_retains_failed_session(tmp_path):
    app = make_agent(tmp_path)
    adapter = app.adapters["qq"]
    calls = []
    fail_first = True

    async def close_first():
        calls.append("first")
        if fail_first:
            raise OSError("fixture transient close error")

    async def close_second():
        calls.append("second")

    for aid, closer in (("qq01", close_first), ("qq02", close_second)):
        adapter._sessions[aid] = QQSession(Account(aid, "qq", "running"), SimpleNamespace(close=closer))
    supervisor = asyncio.create_task(_stop_until_complete(app))
    try:
        report = await app.stop(wait_s=0.14)
        assert "second" in calls, calls
        assert report["phase"] == "DRAINING" and not report["quiescent"], report
        assert any(item.get("owner") == "qq" for item in report["pending"])
        assert {"owner": "qq", "code": "QQ_SESSIONS_CLOSE_FAILED"} in report["errors"]
        assert "fixture transient close error" not in json.dumps(report)
        assert adapter.session_of("qq01") is None
        assert app.store.con.execute("SELECT 1").fetchone()[0] == 1
    finally:
        fail_first = False
        await asyncio.wait_for(supervisor, 4)
    complete = await app.stop()
    assert complete["phase"] == "STOPPED"
    assert calls.count("second") == 1 and calls.count("first") >= 2
    assert adapter.session_of("qq01") is None and adapter.session_of("qq02") is None


@pytest.mark.asyncio
async def test_qq_failed_account_stop_is_removed_from_use_and_retried_on_app_stop(tmp_path):
    app = make_agent(tmp_path)
    adapter = app.adapters["qq"]
    app.store.ensure_account("qq01", "qq", state="running", self_uid="fixture-qq")
    active = Account("qq01", "qq", "running", self_uid="fixture-qq")
    attempts = []

    async def close():
        attempts.append("close")
        if len(attempts) == 1:
            raise OSError("fixture account close failure")

    async def action(*args):
        pytest.fail("a closing session must not execute native requests")

    session = QQSession(active, SimpleNamespace(close=close, call_action=action))
    adapter._sessions[active.id] = session
    active.extra["_qq_session_generation"] = session.generation
    stale = Account(active.id, "qq", "running", self_uid=active.self_uid,
                    extra={"_qq_session_generation": object()})
    try:
        await adapter.stop(stale, graceful=True)
        assert attempts == []
        with pytest.raises(OSError, match="fixture account close failure"):
            await adapter.stop(active, graceful=True)
        await adapter.get_state(active)
        rebound = Account(active.id, "qq", "running", self_uid="fixture-other")
        await adapter.stop(rebound, graceful=True)
        assert attempts == ["close"]
    finally:
        complete = await app.stop(wait_s=3)
    assert complete["phase"] == "STOPPED"
    assert attempts == ["close", "close"]


@pytest.mark.asyncio
async def test_qq_rebinding_retries_old_close_before_connecting_new_identity(tmp_path, monkeypatch):
    app = make_agent(tmp_path)
    adapter = app.adapters["qq"]
    new_transport = FakeOneBot(self_id=49000001, nickname="Fixture QQ")
    monkeypatch.setattr(adapter, "_transport_factory", lambda _: new_transport)
    aid = "qq01"
    close_attempts = []

    async def close():
        close_attempts.append(new_transport.connect_calls)
        if len(close_attempts) == 1:
            raise OSError("fixture earlier connection close failure")

    old = Account(aid, "qq", "running", self_uid="fixture-previous")
    adapter._sessions[aid] = QQSession(old, SimpleNamespace(close=close))
    rebound = Account(aid, "qq", "running", self_uid="49000001", extra={"login_pending": True})
    app.store.ensure_account(aid, "qq", state="running", self_uid=rebound.self_uid)
    try:
        with pytest.raises(OSError, match="earlier connection close failure"):
            await adapter.start(rebound)
        assert new_transport.connect_calls == 0 and adapter.session_of(aid) is None
        await adapter.start(rebound)
        assert close_attempts == [0, 0]
        assert new_transport.connect_calls == 1
        assert adapter.session_of(aid).acct.self_uid == rebound.self_uid
    finally:
        await app.stop(wait_s=3)


@pytest.mark.asyncio
async def test_websocket_close_retries_the_same_handle_after_failure(monkeypatch):
    calls = []

    async def close():
        calls.append("close")
        if len(calls) == 1:
            raise OSError("fixture temporary socket close failure")

    async def connect(url, **kwargs):
        calls.append("connect")
        return SimpleNamespace(close=close)

    monkeypatch.setattr("websockets.connect", connect)
    transport = WebsocketsTransport()
    await transport.connect("ws://127.0.0.1:1")
    calls.clear()
    with pytest.raises(OSError, match="temporary socket close failure"):
        await transport.close()
    await transport.close()
    await transport.close()
    assert calls == ["close", "close"]


def make_started_host(app, root, leased_collector, *, clock=None, uploads=None):
    from relay.file_gateway import GatewayAuth
    from relay.gateway_paths import InstitutionKeys

    keys = InstitutionKeys.from_auth(GatewayAuth("fixture-only", b"abcdef0123456789"))
    host = InstitutionCollectorHost(
        store=app.store, bus=app.bus, loop=asyncio.get_running_loop(), keys=keys,
        config={"workbench_name": "Fixture Station"}, settings=app.collector_reporting_settings,
        data_dir=root, legacy_inbox_disabled=lambda: True, friends_provider=app._xunjia_institution_friends,
        organization_provider=lambda row: {},
        client_factory=lambda path: SimpleNamespace(upload=lambda name, blob: uploads.append(blob)),
        **({"clock": clock} if clock else {}),
    )
    leased_collector(host)
    host._starting = asyncio.get_running_loop().create_future()
    host._starting.set_result(None)
    return host


@pytest.mark.asyncio
async def test_offline_publish_retries_in_same_managed_shutdown(tmp_path, monkeypatch, leased_collector):
    app = make_agent(tmp_path)
    host = app.xunjia_v22_host = make_started_host(app, tmp_path, leased_collector)
    loop = asyncio.get_running_loop()
    first_failure, retry_started = asyncio.Event(), asyncio.Event()
    release, leases = threading.Event(), []
    leave = host._lease.__exit__

    def release_lease(*args):
        result = leave(*args)
        leases.append("released")
        return result

    monkeypatch.setattr(host._lease, "__exit__", release_lease)
    attempts = []

    def publish(rows):
        attempts.append(rows)
        if len(attempts) == 1:
            loop.call_soon_threadsafe(first_failure.set)
            raise OSError("fixture transient upload error")
        loop.call_soon_threadsafe(retry_started.set)
        assert release.wait(8)

    monkeypatch.setattr(host.publisher, "directory", publish)
    supervisor = asyncio.create_task(_stop_until_complete(app))
    try:
        await asyncio.wait_for(first_failure.wait(), 2)
        retry = asyncio.create_task(retry_started.wait())
        try:
            await asyncio.wait((supervisor, retry), timeout=6, return_when=asyncio.FIRST_COMPLETED)
            assert retry_started.is_set() and not supervisor.done(), "automatic shutdown stopped after the first error"
        finally:
            retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)
        report = await app.stop(wait_s=0.03)
        assert report["phase"] == "DRAINING" and not report["quiescent"]
        assert any(item.get("owner") == "collector" for item in report["pending"])
        assert {"owner": "collector", "code": "OFFLINE_SNAPSHOT_NOT_UPLOADED"} in report["errors"]
        assert "fixture transient upload error" not in json.dumps(report)
        assert leases == []
        assert app.store.con.execute("SELECT 1").fetchone()[0] == 1
    finally:
        release.set()
        await asyncio.gather(asyncio.wait_for(supervisor, 4), return_exceptions=True)
        complete = await app.stop(wait_s=3)
    assert complete["phase"] == "STOPPED" and leases == ["released"]
    assert len(attempts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [{"ok": True}, {"data": [{"nickname": "Fixture"}]}, {"data": "bad"}])
async def test_wechat_bad_directory_keeps_last_publication_and_pending_generation(tmp_path, broken, leased_collector):
    from relay.protocol import Codec

    clock = [1700000000.0]
    response = {"data": [{"userName": "fixture-peer"}]}

    async def transport(method, url, headers, body, timeout):
        path = urlsplit(url).path
        if path.endswith("/sessions"):
            data = response
        else:
            assert path.endswith("/status"), path
            data = {"enabled": True, "wechat": {"running": True, "logged_in": True, "wxid": "fixture-native"},
                    "chatlog": {"running": True, "key_ok": True}}
        return 200, {}, json.dumps(data).encode()

    app = make_agent(tmp_path, transport=transport)
    app.store.ensure_account("wx01", "wechat", state="running", self_uid="fixture-native")
    uploads = []
    host = app.xunjia_v22_host = make_started_host(app, tmp_path, leased_collector, clock=lambda: clock[0], uploads=uploads)
    publisher = host.publisher
    key = publisher.account_key("fixture-native", "wechat")
    codec = Codec(host.keys.binding(host.workbench, "fixture-native", channel="wechat"), clock=lambda: clock[0])
    try:
        publisher.request_sync(key)
        await asyncio.to_thread(host.metadata_once)
        assert len(codec.unpack(uploads[-1])["payload"]["contacts"]) == 1
        previous_publication = publisher.last("friends:" + key)

        response = broken
        clock[0] += 1
        publisher.request_sync(key)
        pending = publisher.pending_sync()
        await asyncio.to_thread(host.metadata_once)
        actual_uploads = len(uploads)
        assert actual_uploads == 1
        assert publisher.last("friends:" + key) == previous_publication
        assert publisher.pending_sync() == pending

        response = {"data": []}
        clock[0] += 1
        await asyncio.to_thread(host.metadata_once)
        assert len(uploads) == 2 and publisher.pending_sync() == []
        assert codec.unpack(uploads[-1])["payload"]["contacts"] == []
    finally:
        await app.stop(wait_s=3)


SEED = {"base_url": "https://fixture.invalid", "workbench_name": "Fixture Station",
        "key": "fixture-only", "sm4_key": "abcdef0123456789"}


@pytest.mark.asyncio
async def test_clear_saved_ca_path_and_omit_preserved_settings(tmp_path, monkeypatch):
    # Certificate validation is unrelated to the persistence behavior here.
    monkeypatch.setattr("relay.file_gateway_connection.connection_client", lambda *args, **kwargs: None)
    store = Store(str(tmp_path / "settings.sqlite")).open()
    settings = CollectorReportingSettings(store, FakeVault(), SEED)
    try:
        await settings.save({"ca_file": "fixture-ca.pem"}, actor="fixture")
        before = settings.saved()
        await settings.save({}, actor="fixture")
        assert settings.saved() == before

        await settings.save({"ca_file": ""}, actor="fixture")
        after = settings.saved()
        assert not after.get("ca_file") and after["revision"] != before["revision"]
        assert after["workbench_id"] == before["workbench_id"]
        assert after["base_url"] == before["base_url"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_failed_vault_compensation_is_retried_after_settings_reopen(tmp_path, monkeypatch):
    database = str(tmp_path / "settings.sqlite")
    store, vault = Store(database).open(), FakeVault()
    settings = CollectorReportingSettings(store, vault, SEED)
    try:
        await settings.save({}, actor="fixture")
        original_ref = settings.saved()["credentials_ref"]
        original_refs = set(vault.entries)
        write = store.settings_set

        def fail_config_write(key, value, **kwargs):
            if key == SETTINGS_KEY:
                raise sqlite3.OperationalError("fixture configuration write failure")
            return write(key, value, **kwargs)

        async def fail_delete(name):
            raise VaultUnavailable("fixture temporary vault outage")

        with monkeypatch.context() as mocks:
            mocks.setattr(store, "settings_set", fail_config_write)
            mocks.setattr(vault, "delete", fail_delete)
            with pytest.raises(OssboxSettingsError, match="collector_save_failed"):
                await settings.save({"workbench_name": "Failed Station"}, actor="fixture")
        assert settings.saved()["credentials_ref"] == original_ref
        orphan, = set(vault.entries) - original_refs
    finally:
        store.close()

    store = Store(database).open()
    settings = CollectorReportingSettings(store, vault, SEED)
    try:
        await settings.save({"workbench_name": "Recovered Station"}, actor="fixture")
        remaining = set(vault.entries)
        assert orphan not in remaining
        assert await vault.read(settings.saved()["credentials_ref"]) is not None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_vault_cleanup_waits_for_the_candidate_put_that_completes_after_timeout(tmp_path):
    database = str(tmp_path / "settings.sqlite")
    store = Store(database).open()
    release = asyncio.Event()
    unrelated = "fixture/unrelated"
    entries = {unrelated: "fixture content"}
    calls = []
    late_put = candidate = None
    delay_next_put = False

    async def commit_late(name, value):
        await release.wait()
        entries[name] = value

    async def request(method, path, **options):
        nonlocal late_put, candidate, delay_next_put
        assert path.startswith("/wa/v1/vault/")
        name = path.removeprefix("/wa/v1/vault/").removesuffix("/read")
        calls.append((method, name))
        if method == "PUT":
            value = options["json"]["value"]
            if delay_next_put:
                delay_next_put = False
                candidate = name
                late_put = asyncio.create_task(commit_late(name, value))
                raise WinAgentUnavailable("unreachable")
            entries[name] = value
            return 204, None
        if method == "HEAD":
            return (200 if name in entries else 404), None
        if method == "DELETE":
            entries.pop(name, None)
            return 204, None
        assert method == "POST" and path.endswith("/read")
        return (200, {"value": entries[name]}) if name in entries else (404, None)

    vault = WinAgentVault(SimpleNamespace(request=request))
    settings = CollectorReportingSettings(store, vault, SEED)
    try:
        await settings.save({}, actor="fixture")
        active = settings.saved()["credentials_ref"].removeprefix("vault://")
        delay_next_put = True
        with pytest.raises(OssboxSettingsError, match="vault_unavailable"):
            await settings.save({"workbench_name": "Delayed Station"}, actor="fixture")
        assert candidate and candidate not in entries and candidate != active

        store.close()
        store = Store(database).open()
        settings = CollectorReportingSettings(store, vault, SEED)
        assert (await settings.view_async())["configured"]
        assert ("HEAD", candidate) in calls and ("DELETE", candidate) not in calls
        assert candidate not in entries and set(entries) == {active, unrelated}

        release.set()
        await asyncio.wait_for(late_put, 2)
        assert candidate in entries
        assert (await settings.view_async())["configured"]
        assert (await settings.view_async())["configured"]
        assert set(entries) == {active, unrelated}
        assert [name for method, name in calls if method == "DELETE"] == [candidate]
    finally:
        release.set()
        if late_put is not None:
            await asyncio.gather(late_put, return_exceptions=True)
        store.close()
