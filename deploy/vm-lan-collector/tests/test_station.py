from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from loopback_gateway import gateway
from replay_contract import exercise
from qtrade_agent.adapters.base import Account
from qtrade_agent.adapters.qidian.maindb import LocalSqliteMainDb
from qtrade_agent.config import AgentConfig
from qtrade_agent.installer_bootstrap import bind_console_token
from qtrade_agent.models import Command
from qtrade_agent.ossbox.claim_wire import claim_reply_path
from qtrade_agent.runtime import FakeAdb, FakeContainers
from qtrade_agent.store import Store
from relay.file_gateway import GatewayAuth
from relay.file_gateway_connection import connection_client
from relay.gateway_paths import CONTRACT, DIRECTORY_PATH, InstitutionKeys, account_paths
from relay.protocol import Codec, envelope

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from station import DeploymentError, build_station, check_database, deployment_seed, station_lock


class StationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_database_identity_and_lock(self):
        store = Store(str(self.root / "agent.db")).open()
        store.settings_set("collector.identity", {"workbench_id": "original"})
        store.close()
        with self.assertRaisesRegex(DeploymentError, "WORKBENCH_MISMATCH"):
            check_database(self.root / "agent.db", {"workbench_id": "other"})
        with station_lock(self.root):
            with self.assertRaisesRegex(DeploymentError, "ALREADY_RUNNING"), station_lock(self.root):
                self.fail("second station acquired the database")

    def test_missing_credential_key_and_wrong_institution(self):
        with self.assertRaises(FileNotFoundError):
            deployment_seed({}, self.root)
        with gateway(self.root) as (url, calls):
            auth = self.root / "institution-auth.yaml"
            auth.write_text('key: "isolated-key"\nsm4_key: "1234567890abcdef"\n')
            auth.chmod(0o644)
            with self.assertRaisesRegex(DeploymentError, "CREDENTIAL_PERMISSIONS"):
                deployment_seed({}, self.root)
            auth.chmod(0o600)
            with self.assertRaisesRegex(DeploymentError, "INSTITUTION_MISMATCH"):
                deployment_seed({"institution_id": uuid4().hex}, self.root)
            (self.root / "client.key").write_text("invalid synthetic key")
            correct = InstitutionKeys.from_auth(GatewayAuth.from_file(auth)).institution_id
            spec = dict(institution_id=correct, workbench_id="test", workbench_name="Synthetic",
                        base_url=url, ca_file=str(self.root / "client.crt"))
            from qtrade_agent.ossbox.errors import OssboxSettingsError
            with self.assertRaises(OssboxSettingsError) as blocked:
                deployment_seed(spec, self.root)
            self.assertEqual(blocked.exception.reason, "file_tls_client_cert_invalid")
            self.assertEqual(calls, [])

    def test_directory_claim_context_and_lost_identity(self):
        with gateway(self.root) as (url, calls):
            asyncio.run(check_station(self.root, url, "online"))
            self.assertIn(("/api/files/upload", DIRECTORY_PATH), calls)

    def test_signed_command_waits_and_settles_once(self):
        import os
        with gateway(self.root) as (url, calls):
            kind = "admission-baseline" if os.environ.get("QTRADE_TEST_ADMISSION_BASELINE") == "1" else "admission"
            asyncio.run(check_station(self.root, url, kind))

    def test_post_claim_loss_before_port_is_recoverable_across_restart(self):
        with gateway(self.root) as (url, calls):
            asyncio.run(check_station(self.root, url, "admission-restart"))

    def test_revoked_owner_and_prior_crash_do_not_dispatch(self):
        with gateway(self.root) as (url, calls):
            asyncio.run(check_station(self.root, url, "admission-owner"))

    def test_historical_bus_proof_precedes_expiry_after_receiver_restore(self):
        with gateway(self.root) as (url, calls):
            asyncio.run(check_station(self.root, url, "admission-history"))

    def test_exact_offline_claim(self):
        import os
        mode = "replay-baseline" if os.environ.get("QTRADE_TEST_BASELINE") == "1" else "replay"
        with gateway(self.root) as (url, calls):
            asyncio.run(check_station(self.root, url, mode))

    def test_recorded_claim_survives_lost_upload_and_host_restart(self):
        attempts = []
        def reject_first_reply(path, name, wire):
            if not path.startswith("xc"):
                return False
            attempts.append((name, wire))
            return "after" if len(attempts) == 1 else None
        with gateway(self.root, reject_upload=reject_first_reply) as (url, calls):
            asyncio.run(check_station(self.root, url, "replay-restart"))
        assert len(attempts) >= 3 and attempts[0] == attempts[1] == attempts[2]

    def test_missing_identity_recovers_in_the_same_running_host(self):
        with gateway(self.root) as (url, calls):
            asyncio.run(check_station(self.root, url, "late", calls))

    def test_shutdown_during_passive_probe_does_not_create_an_account(self):
        with gateway(self.root) as (url, calls):
            asyncio.run(check_station(self.root, url, "stopping", calls))
            self.assertFalse(any(route.startswith("xd") for _, route in calls))

    def test_unverified_empty_and_retained_workbenches(self):
        for kind in ("empty", "retained"):
            path = self.root / kind
            path.mkdir()
            with self.subTest(kind=kind), gateway(path) as (url, calls):
                asyncio.run(check_station(path, url, kind))
                self.assertIn(("/api/files/upload", DIRECTORY_PATH), calls)
                self.assertFalse(any(route.startswith("xd") for _, route in calls))


async def api_request(app, method, path, token=None, body=None):
    raw = json.dumps(body).encode() if body is not None else b""
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]
    if token:
        headers.append((b"authorization", ("Bearer " + token).encode()))
    scope = dict(type="http", asgi={"version": "3.0", "spec_version": "2.4"}, http_version="1.1",
                 method=method, scheme="http", path=path, raw_path=path.encode(), query_string=b"",
                 root_path="", headers=headers, client=("127.0.0.1", 34000), server=("127.0.0.1", 18650))
    response = []
    async def send(event):
        response.append(event)
    consumed = False
    async def receive():
        nonlocal consumed
        if consumed:
            await asyncio.Future()
        consumed = True
        return {"type": "http.request", "body": raw, "more_body": False}
    await asyncio.wait_for(app(scope, receive, send), timeout=5)
    return response[0]["status"], json.loads(b"".join(e.get("body", b"") for e in response))


async def check_station(root, url, kind, calls=()):
    uid = "10001"
    wb = uuid4().hex
    auth = GatewayAuth("test-" + uuid4().hex, secrets.token_hex(8).encode())
    keys = InstitutionKeys.from_auth(auth)
    authfile = root / "institution-auth.yaml"
    authfile.write_text(f'key: "{auth.key}"\nsm4_key: "{auth.sm4_key.decode()}"\n')
    authfile.chmod(0o600)
    spec = dict(institution_id=keys.institution_id, expected_uid=uid, workbench_id=wb,
                workbench_name="Isolated VM", base_url=url, ca_file=str(root / "client.crt"))
    cfg = AgentConfig()
    cfg = replace(cfg, api=replace(cfg.api, bind="127.0.0.1"))
    token = secrets.token_urlsafe(32)
    bind_console_token(cfg, str(root / "agent.db"), token)
    db = Store(str(root / "agent.db")).open()
    db.settings_set("collector.identity", {"workbench_id": wb})
    if kind == "retained":
        db.create_account(channel="qidian", label="Isolated slot", login_mode="manual", quota_mb=256)
        db.transition("qd01", "running", self_uid=uid, desired_state="running")
    db.close()
    native_db = root / "synthetic-native.db"
    with sqlite3.connect(native_db) as native:
        native.execute("CREATE TABLE synthetic_native (id INTEGER)")

    def simulated_device(cfg, *, accounts_dir):
        return cfg, {"containers": FakeContainers(), "adb": FakeAdb(),
                     "maindb_factory": lambda *_: LocalSqliteMainDb(str(native_db))}

    entered_probe = asyncio.Event()
    continue_probe = asyncio.Event()
    next_uids = []
    async def attach(agent, *, expected_uid):
        if kind == "stopping" and native_uid:
            entered_probe.set()
            await continue_probe.wait()
        actual_uid = next_uids.pop(0) if next_uids else native_uid
        if (not kind.startswith("admission") and kind not in ("online", "late", "stopping", "replay", "replay-baseline", "replay-restart")) or not actual_uid:
            raise RuntimeError("ATTACH_NATIVE_IDENTITY_UNVERIFIED")
        observed = time.time() - proof_age
        return {"slot": "qd01", "uid": actual_uid, "serial": "127.0.0.1:16001", "container_id": "7" * 64,
                "app_version": "6.9.7", "observed_at": observed, "expires_at": observed + 60}

    device_ui = FakeAdb()
    agent, api = build_station(cfg, spec, root, root, device_options=simulated_device, attach=attach,
                               business_ui_factory=lambda containers: device_ui)
    assert agent.adapters["qidian"] is agent.bus.adapters["qidian"]
    assert agent.adapters["qidian"]._ui is agent.qidian_ui
    assert agent.qidian_ui._adb is device_ui and agent.runtime._adb is not device_ui
    public = dict(base_url=url, client_key_file=str(root / "client.key"),
                  client_cert_file=str(root / "client.crt"), ca_file=str(root / "client.crt"))
    def client(path):
        return connection_client(public, auth, path=path)

    wires = {}
    async def wait_payload(path, account, match):
        # The VM's durable volume must fsync the SDK's initial ledger and
        # publication schemas before its first online directory is eligible.
        end = time.monotonic() + 90
        consumer = client(path)
        codec = Codec(keys.binding(wb, account))
        while time.monotonic() < end:
            item = await asyncio.to_thread(consumer.download)
            if item:
                payload = codec.unpack(item.content)["payload"]
                if match(payload):
                    wires.setdefault(path, []).append(item.content)
                    return payload
            await asyncio.sleep(.10)
        raise AssertionError("missing signed result on " + path + "; host " + str(agent.xunjia_v22_host.errors))

    # Inject the device evidence at the station boundary. The production
    # create/registration, login completion, collector and signed wire run.
    native_uid = None if kind in ("late", "stopping") else uid
    proof_age = 0
    with patch.object(agent.qidian_ui, "_read_shell", AsyncMock(side_effect=AssertionError("legacy probe used"))):
        async with api.router.lifespan_context(api):
            endpoint = "/api/v1/settings/ossbox"
            assert (await api_request(api, "GET", endpoint))[0] == 401
            code, status = await api_request(api, "GET", endpoint, token)
            assert code == 200 and status["applied"] and status["institution_runtime"]["workbench_id"] == wb
            assert (await api_request(api, "PUT", endpoint, token, {}))[0] == 405
            assert (await api_request(api, "POST", endpoint + "/test", token, {"base_url": "https://other.invalid"}))[0] == 400
            assert (await api_request(api, "POST", endpoint + "/test", token, {}))[1]["authenticated"]
            if kind in ("late", "stopping"):
                original_host = agent.xunjia_v22_host
                empty = await wait_payload(DIRECTORY_PATH, "directory", lambda p: p["op"] == "directory")
                assert empty["accounts"] == [] and not agent.station_attached
                assert "qidian_poll_all" not in agent.scheduler.jobs
                assert not any(route.startswith("xd") for _, route in calls)
                if kind == "stopping":
                    native_uid = uid
                    agent.scheduler.trigger("collector_reporting_recovery")
                    await asyncio.wait_for(entered_probe.wait(), 18)
                    stop = asyncio.create_task(agent.stop())
                    while agent._stop_task is None:
                        await asyncio.sleep(0)
                    continue_probe.set()
                    await asyncio.wait_for(stop, 40)
                    with sqlite3.connect((root / "agent.db").as_uri() + "?mode=ro", uri=True) as checked:
                        assert checked.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
                    return
                async def check_now():
                    async with asyncio.timeout(30):
                        while agent.scheduler.jobs["collector_reporting_recovery"]._running:
                            await asyncio.sleep(.02)
                    agent._next_identity_check = 0
                    assert await agent.scheduler.run_once("collector_reporting_recovery")
                native_uid = "99999"
                await check_now()
                assert original_host.errors["device:qd01"] == "ATTACH_NATIVE_UID_MISMATCH"
                assert not agent.store.list_accounts() and not original_host.hosts
                native_uid = uid
                next_uids.extend((uid, None))
                await check_now()
                assert original_host.errors["device:qd01"] == "ATTACH_NATIVE_IDENTITY_UNVERIFIED"
                assert not agent.store.list_accounts()
                total = agent.pool.wsl_budget() + agent.store.pool_get("wsl")["reserved_mb"]
                agent.pool.set_wsl_total(1)
                await check_now()
                assert original_host.errors["device:qd01"] == "STATION_MEMORY_BUDGET_EXHAUSTED"
                assert not agent.store.list_accounts() and not any(route.startswith("xd") for _, route in calls)
                agent.pool.set_wsl_total(total)
                # No trigger or restart from here. The ordinary scheduler must
                # attach this slot and publish an online directory by itself.
            elif not kind.startswith("admission") and kind not in ("online", "replay", "replay-baseline", "replay-restart"):
                assert status["institution_runtime"]["errors"]["device:qd01"] == "ATTACH_NATIVE_IDENTITY_UNVERIFIED"
                directory = await wait_payload(DIRECTORY_PATH, "directory", lambda p: p["op"] == "directory")
                assert [row["online"] for row in directory["accounts"]] == ([] if kind == "empty" else [False])
                assert agent.xunjia_v22_host.hosts == {}
                assert "qidian_poll_all" not in agent.scheduler.jobs
                return
            directory = await wait_payload(DIRECTORY_PATH, "directory",
                                           lambda p: any(r["online"] for r in p.get("accounts", [])))
            row, = directory["accounts"]
            if kind == "late":
                assert agent.xunjia_v22_host is original_host
                assert not agent._waiting_for_identity and agent._paused_account_jobs == ()
                assert "qidian_poll_all" in agent.scheduler.jobs and "qidian_gaps_all" in agent.scheduler.jobs
                assert "device:qd01" not in original_host.errors
                assert agent.scheduler.jobs["qidian_poll_all"]._task is not None
                with patch.object(agent, "attach_station_account", AsyncMock(side_effect=AssertionError("already attached"))) as attach_again:
                    await agent._collector_recovery_tick()
                    attach_again.assert_not_awaited()
            assert (row["account_id"], row["account_uid"]) == ("qd01", uid)
            assert "negotiation-v22-account-claim" in row["capabilities"]
            account = agent.store.get_account_full("qd01")
            assert account["self_uid"] == uid and account["desired_state"] == "running"
            assert account["adb_serial"] == "127.0.0.1:16001" and account["container_id"] == "7" * 64
            assert agent.store.settings_get("seq.qidian") == 1
            states = agent.store.con.execute(
                "SELECT json_extract(payload_json,'$.state') FROM events_outbox "
                "WHERE target='ws' AND account_id='qd01' AND event='account_state' ORDER BY seq"
            ).fetchall()
            assert [r[0] for r in states] == ["created", "provisioning", "starting", "logging_in", "running"]
            await agent.attach_station_account()
            assert agent.store.settings_get("seq.qidian") == 1
            paths = account_paths(wb, uid)
            binding = keys.binding(wb, uid)
            claim = dict(contract=CONTRACT, op="claim_account", request_id=uuid4().hex,
                         consumer_id=uuid4().hex, holder_id="test-seat", expected_generation=0,
                         context_id=uuid4().hex, context_version=int(time.time()*1e6), renewal_challenge=uuid4().hex)
            now = time.time()
            data = envelope(binding, "manifest", claim, message_id=uuid4().hex, created_at=now, expires_at=now + 120)
            input_wire = Codec(binding).pack(data)
            await asyncio.to_thread(client(paths["downlink_path"]).upload, "claim.bin", input_wire)
            exclusive = claim_reply_path(keys.institution_id, wb, "qidian", uid, claim["consumer_id"])
            result = await wait_payload(exclusive, uid, lambda p: p["op"] == "account_claim_result")
            assert result["status"] == "granted" and result["generation"] == 1
            assert result["request_id"] == claim["request_id"]
            ready = await wait_payload(paths["uplink_path"], uid, lambda p: p.get("op") == "context_ready")
            assert ready["renewal_challenge"] == claim["renewal_challenge"]
            assert ready["context_id"] == claim["context_id"] and ready["context_version"] == claim["context_version"]
            host = agent.xunjia_v22_host
            if kind.startswith("admission"):
                from admission_contract import AdmissionRun, condition
                run = AdmissionRun(keys,wb,uid,claim["context_id"],client,None if kind=="admission-baseline" else root/"ui-locks")
                run.bind(agent)
                async def power(on):
                    nonlocal native_uid
                    native_uid = uid if on else None
                    await host.probe_presence_once()
                if kind=="admission-baseline":
                    await run.before_claim(power,baseline=True)
                    return
                if kind=="admission-history":
                    snapshots = root/"before-business"
                    files = run.snapshot_receivers(snapshots)
                    delivered = []
                    for peer in ("10004","10006","10010"):
                        original = run.command(peer=peer, lifetime=27)
                        packet = run.packet(original)
                        await run.upload_packet(packet)
                        old = await run.receipt(original, "sent")
                        await condition(lambda: run.acked(packet[0]) == 1)
                        delivered.append((original, packet, old))
                    assert len(run.actions) == 3
                    opaque = run.command(peer="10008", lifetime=2)
                    opaque_packet = run.packet(opaque)
                    assert agent.store.idem_claim(account_id="qd01",key=opaque["command_id"],op="send_text",
                        args_hash=run.host.port._args_hash(opaque),trace_id=uuid4().hex,now_ms=agent.clock(),ttl_days=7)
                    missing = run.command(peer="10009", lifetime=2)
                    missing_packet = run.packet(missing)
                    await agent.stop()
                    # This is an isolated restored receiver. Preserve the Bus
                    # database and its original action and independent readback.
                    for path in files:
                        run.copy_database(snapshots/path.name, path)
                    await asyncio.sleep(max(0, max(c["expires_at"] for c,_,_ in delivered)-time.time()+.099))
                    agent, api2 = build_station(cfg,spec,root,root,device_options=simulated_device,attach=attach,
                                                business_ui_factory=lambda containers: device_ui)
                    run.bind(agent)
                    async with api2.router.lifespan_context(api2):
                        host = agent.xunjia_v22_host
                        await condition(lambda: bool(host.hosts))
                        bad = dict(delivered[0][0], context_id=uuid4().hex)
                        from relay.protocol import ProtocolError
                        try:
                            await asyncio.to_thread(run.host.ledger.settle_expired, bad)
                        except ProtocolError as exc:
                            assert str(exc) == "ORIGINAL_BUS_COMMAND_IDENTITY_CONFLICT"
                        else:
                            raise AssertionError("different signed context accepted as historical evidence")
                        assert not run.records(bad)
                        for i,(original, packet, old) in enumerate(delivered):
                            assert not run.records(original) and time.time()>original["expires_at"]
                            if i == 0:
                                source = await run.upload_packet(packet)
                            else:
                                source = await run.upload(original, "query" if i == 1 else "cancel")
                            recovered = await run.receipt(original,"sent")
                            await condition(lambda: run.acked(source)==1)
                            assert (recovered["native_id"], recovered["executed_at"]) == (old["native_id"], old["executed_at"])
                            assert run.records(original) == [("sent",old["evidence"])]
                            if i == 2:
                                with run.host.ledger._db() as db:
                                    assert db.execute("SELECT 1 FROM rx_tombstone WHERE scope=? AND command_id=?",
                                                      (run.host.ledger.scope,original["command_id"])).fetchone()
                        await run.upload_packet(opaque_packet)
                        unverified = await run.receipt(opaque,"unknown")
                        assert unverified["evidence"] == "qidian-original-command-unverified"
                        await run.upload_packet(missing_packet)
                        expired = await run.receipt(missing,"failed")
                        assert expired["evidence"] == "command-expired-before-execution"
                        assert len(run.actions)==3
                    return
                if kind=="admission-owner":
                    historical=run.command(peer="10008")
                    failed = await asyncio.to_thread(run.host.ledger.execute, historical,
                        lambda signed: {"status":"failed","evidence":"collector-account-offline"})
                    assert failed["status"]=="failed"
                    original_audit=run.records(historical)
                    historical_source=await run.upload(historical)
                    reused=await run.receipt(historical,"failed")
                    await condition(lambda:run.acked(historical_source)==1)
                    assert reused["evidence"]=="collector-account-offline" and run.records(historical)==original_audit
                    bus_known=run.command(peer="10007")
                    assert agent.store.idem_claim(account_id="qd01",key=bus_known["command_id"],op="send_text",
                        args_hash=run.host.port._args_hash(bus_known),trace_id=uuid4().hex,now_ms=agent.clock(),ttl_days=7)
                    known_src=await run.upload(bus_known)
                    bus_result=await run.receipt(bus_known,"unknown")
                    assert bus_result["evidence"]=="qidian-original-command-unverified"
                    await condition(lambda:run.acked(known_src)==1)
                    assert not run.actions
                    class SimulatedCrash(BaseException):
                        pass
                    def crash(command):
                        raise SimulatedCrash()
                    unresolved=run.command()
                    try:
                        await asyncio.to_thread(run.host.ledger.execute, unresolved, crash)
                    except SimulatedCrash:
                        pass
                    assert run.records(unresolved)==[("pending","native-execution-claimed")]
                    await run.upload(unresolved)
                    result=await run.receipt(unresolved,"unknown")
                    assert result["evidence"]=="durable-pending-requires-reconciliation"
                    assert not run.actions and not agent.store.qidian_claims("qd01",unresolved["command_id"])
                    target,mid = await run.before_claim(power)
                    release=dict(contract=CONTRACT,op="release_account",request_id=uuid4().hex,expected_generation=1,
                                 consumer_id=claim["consumer_id"],holder_id=claim["holder_id"],context_id=claim["context_id"])
                    stamp=time.time()
                    released_env=envelope(binding,"manifest",release,message_id=uuid4().hex,created_at=stamp,expires_at=stamp+60)
                    await asyncio.to_thread(client(paths["downlink_path"]).upload,"release.bin",Codec(binding).pack(released_env))
                    released=await wait_payload(exclusive,uid,lambda p:p.get("request_id")==release["request_id"])
                    assert released["status"]=="released"
                    result=await run.receipt(target,"cancelled")
                    assert result["evidence"]=="account-selection-changed"
                    await condition(lambda:run.acked(mid)==1)
                    assert not run.actions
                    return
                if kind=="admission-restart":
                    cmd,mid = await run.after_claim(power)
                    await agent.stop()
                    native_uid = uid
                    agent, api2 = build_station(cfg,spec,root,root,device_options=simulated_device,attach=attach,
                                                business_ui_factory=lambda containers: device_ui)
                    run.bind(agent)
                    async with api2.router.lifespan_context(api2):
                        host = agent.xunjia_v22_host
                        answer=await run.receipt(cmd,"sent")
                        await condition(lambda: run.acked(mid)==1)
                        assert answer["native_id"]==run.actions[0] and len(run.actions)==1
                        duplicate=await run.upload(cmd)
                        await condition(lambda: run.acked(duplicate)==1)
                        assert len(run.actions)==1
                    return
                cmd,mid = await run.before_claim(power)
                short=run.command(lifetime=4)
                delayed=await run.upload(short)
                result=await run.receipt(short,"failed")
                assert result["evidence"]=="command-expired-before-execution"
                await condition(lambda:run.acked(delayed)==1)
                assert run.acked(mid)==0 and not run.actions and not run.records(cmd)
                proof_age=30
                await power(True)
                prepare_count=run.coord.requests
                await condition(lambda:run.coord.requests>prepare_count)
                assert run.acked(mid)==0 and not run.records(cmd) and not run.actions
                proof_age=0
                await power(True)
                answer=await run.receipt(cmd,"sent")
                await condition(lambda: run.acked(mid)==1)
                assert answer["native_id"]==run.actions[0] and len(run.actions)==1
                duplicate=await run.upload(cmd)
                await condition(lambda: run.acked(duplicate)==1)
                assert len(run.actions)==1
                run.coord.set_busy(True)
                expired=run.command(lifetime=3)
                emid=await run.upload(expired)
                er=await run.receipt(expired,"failed")
                assert er["evidence"]=="command-expired-before-execution"
                await condition(lambda: run.acked(emid)==1)
                assert ("pending","native-execution-claimed") not in run.records(expired)
                cancelled=run.command()
                cmid=await run.upload(cancelled)
                await condition(lambda: run.acked(cmid)==0)
                await run.upload(cancelled,"cancel")
                await run.receipt(cancelled,"cancelled")
                await condition(lambda: run.acked(cmid)==1)
                assert len(run.actions)==1 and ("pending","native-execution-claimed") not in run.records(cancelled)
                run.coord.set_busy(False)
                run.uncertain=True
                ambiguous=run.command(peer="10009")
                amid=await run.upload(ambiguous)
                await run.receipt(ambiguous,"unknown")
                await condition(lambda: run.acked(amid)==1)
                await run.upload(ambiguous,"query")
                dup=await run.upload(ambiguous)
                await condition(lambda: run.acked(dup)==1)
                assert len(run.actions)==2 and run.records(ambiguous).count(("pending","native-execution-claimed"))==1
                return
            native_uid = None
            await host.probe_presence_once()
            assert not host.online("qd01", uid)
            if kind in ("replay", "replay-baseline", "replay-restart"):
                async def online_again():
                    nonlocal native_uid
                    native_uid = uid
                    await host.probe_presence_once()
                    assert host.online("qd01", uid)
                if kind == "replay-restart":
                    await agent.stop()
                    native_uid = uid
                    agent, next_api = build_station(cfg, spec, root, root, device_options=simulated_device, attach=attach,
                                                    business_ui_factory=lambda containers: device_ui)
                    async with next_api.router.lifespan_context(next_api):
                        host = agent.xunjia_v22_host
                        await wait_payload(DIRECTORY_PATH, "directory", lambda p: any(r["online"] for r in p["accounts"])
                                           and bool(host.hosts))
                        # The first ready can reach the remote caller before
                        # the original source ACK commits. After restarting,
                        # finish that original before introducing any mutated
                        # request; every recovery upload must be its exact wire.
                        transport = host.hosts["qd01", uid].bridge.adapters["oss"]
                        async with asyncio.timeout(45):
                            while True:
                                with transport.store.db() as db:
                                    ack = db.execute("SELECT acked FROM tx_message WHERE scope=? AND id=?",
                                                     (transport.store.scope, data["message_id"])).fetchone()
                                if ack and ack[0]:
                                    break
                                await asyncio.sleep(.1)
                        xc = client(exclusive)
                        for _ in range(await asyncio.to_thread(xc.pending)):
                            owed = await asyncio.to_thread(xc.download)
                            assert owed is not None and owed.content == wires[exclusive][0]
                        native_uid = None
                        await host.probe_presence_once()
                        await exercise(agent, keys, auth, wb, uid, claim, wires[exclusive][0], input_wire, client, wait_payload, wires,
                                       baseline=False, online_again=online_again)
                else:
                    await exercise(agent, keys, auth, wb, uid, claim, wires[exclusive][0], input_wire, client, wait_payload, wires,
                                   baseline=kind=="replay-baseline", online_again=online_again)
                return
            assert agent.running_qidian_accounts() == []
            acct = Account(id="qd01", channel="qidian", state="running", self_uid=uid)
            cmd = Command(account_id="qd01", op="send_text", args={}, trace_id="test-blocked")
            refusal = await agent.adapters["qidian"].send(acct, cmd)
            assert not refusal.ok and refusal.data["native_action_attempted"] is False
            assert not host.hosts["qd01", uid].online_guard()
            await wait_payload(DIRECTORY_PATH, "directory", lambda p: p["accounts"] and not p["accounts"][0]["online"])
            native_uid = uid
            await host.probe_presence_once()
            assert host.online("qd01", uid)
            proof_age = 59.7
            await host.probe_presence_once()
            assert host.online("qd01", uid)
            await asyncio.sleep(.35)
            assert not host.online("qd01", uid) and not host.directory_rows()[0]["online"]
            proof_age = 90
            await host.probe_presence_once()
            assert not host.online("qd01", uid)
            proof_age = 0
            native_uid = "99999"
            await host.probe_presence_once()
            assert not host.online("qd01", uid)
            assert host.presence["qd01", uid]["code"] == "STATION_NATIVE_UID_MISMATCH"
            assert agent.store.get_account_full("qd01")["self_uid"] == uid


if __name__ == "__main__":
    unittest.main()
