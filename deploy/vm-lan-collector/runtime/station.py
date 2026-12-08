"""Run the institutional collector against one externally managed Qidian slot."""
from __future__ import annotations

import argparse
import asyncio
from copy import copy
from contextlib import asynccontextmanager, closing, contextmanager
import fcntl
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import tomllib

from qtrade_agent.adapters.qidian.adapter import QidianAdapter
from qtrade_agent.app import AgentApp
from qtrade_agent.api.auth import ApiError
from qtrade_agent.ids import login_session_id
from qtrade_agent.main import _stop_until_complete, install_log_masking, load_config
from qtrade_agent.ossbox.collector_fields import public_values, validate_gateway_fields
from qtrade_agent.ossbox.collector_settings import CollectorReportingSettings
from qtrade_agent.ossbox.errors import OssboxSettingsError
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from qtrade_agent.store import code_schema_version
from qtrade_agent.models import CommandError, CommandResult
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import InstitutionKeys
from station_full_poll import StationFullPoll
from station_capacity import CapacityEvidenceError, SlotAdmissionPool, register_capacity
from station_claims import install_claim_replay
from station_admission import install_command_admission


class DeploymentError(RuntimeError):
    pass


ATTACH_HOLDS = {
    "ATTACH_NATIVE_IDENTITY_UNVERIFIED", "ATTACH_NATIVE_UID_MISMATCH", "STATION_CAPACITY_EVIDENCE_INVALID",
    "STATION_MEMORY_BUDGET_EXHAUSTED", "STATION_MEMORY_PRESSURE",
}


def deployment_seed(station, credentials):
    for name in ("institution-auth.yaml", "client.crt", "client.key"):
        info = (credentials / name).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise DeploymentError("STATION_CREDENTIAL_PERMISSIONS")
    auth = GatewayAuth.from_file(credentials / "institution-auth.yaml")
    if InstitutionKeys.from_auth(auth).institution_id != station["institution_id"]:
        raise DeploymentError("STATION_INSTITUTION_MISMATCH")
    public = public_values({
        "base_url": station["base_url"], "workbench_name": station["workbench_name"],
        "client_cert_file": str(credentials / "client.crt"),
        "client_key_file": str(credentials / "client.key"),
        "ca_file": station.get("ca_file", ""),
    })
    secret = {"key": auth.key, "sm4_key": auth.sm4_key.decode("utf-8")}
    validate_gateway_fields(public, secret)
    return {**public, **secret, "workbench_id": station["workbench_id"]}


def check_database(path, station):
    if not path.is_file() or path.is_symlink():
        raise DeploymentError("STATION_DATABASE_NOT_PREPARED")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] != code_schema_version():
            raise DeploymentError("STATION_SCHEMA_MISMATCH")
        row = db.execute("SELECT value_json FROM settings WHERE key='collector.identity'").fetchone()
        if not row or json.loads(row[0]) != {"workbench_id": station["workbench_id"]}:
            raise DeploymentError("STATION_WORKBENCH_MISMATCH")
        if db.execute("SELECT 1 FROM settings WHERE key='collector.reporting' AND value_json!='null'").fetchone():
            raise DeploymentError("STATION_HAS_LOCAL_REPORTING_CONFIGURATION")
        rows = db.execute("SELECT id, channel, seq, self_uid, deleted_ms FROM accounts").fetchall()
        for account, channel, seq, uid, deleted in rows:
            if ((account, channel, seq) != ("qd01", "qidian", 1)
                    or deleted is not None or uid not in (None, "", station["expected_uid"])):
                raise DeploymentError("STATION_DATABASE_SLOT_MISMATCH")


@contextmanager
def station_lock(data):
    # AgentApp.open performs crash recovery before the collector takes its own lease.
    with (data / "collector-service.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeploymentError("STATION_ALREADY_RUNNING") from None
        yield


class DeploymentReportingSettings(CollectorReportingSettings):
    async def save(self, body, *, actor):
        raise OssboxSettingsError("collector_configuration_deployment_managed")

    async def test(self, body):
        # The deployed pair must only ever authenticate its configured gateway.
        if body != {}:
            raise OssboxSettingsError("collector_configuration_deployment_managed")
        return await super().test(body)


class StationQidianAdapter(QidianAdapter):
    def __init__(self, poller, *, observe, **options):
        super().__init__(poller, **options)
        self.observe = observe

    async def send(self, acct, cmd):
        observation = await self.observe(acct)
        if observation["state"] != "online":
            return CommandResult(ok=False, code="NOT_READY", trace_id=cmd.trace_id or "", source="ui",
                                 data={"native_action_attempted": False},
                                 error=CommandError("本站当前无法核准原生账号", reason=observation["code"], retryable=False))
        return await super().send(acct, cmd)


class StationApp(AgentApp):
    def __init__(self, cfg, *, reporting_seed, expected_uid, device_probe, business_ui_factory, capacity_file, **options):
        self.reporting_seed = reporting_seed
        self.station_uid = expected_uid
        self.station_attached = False
        self.device_probe = device_probe
        self.business_ui_factory = business_ui_factory
        self.capacity_file = capacity_file
        self._registration = asyncio.Lock()
        self._waiting_for_identity = False
        self._paused_account_jobs = ()
        self._next_identity_check = 0.0
        self.container_id = None
        self.ui_coordination = None
        self.proof_until = 0.0
        self._guarded_host = None
        super().__init__(cfg, **options)
        self.qidian_full_poll = StationFullPoll(self)

    async def native_proof(self):
        try:
            proof = await asyncio.wait_for(self.device_probe(self, expected_uid=self.station_uid), timeout=14)
        except TimeoutError:
            raise DeploymentError("ATTACH_NATIVE_IDENTITY_UNVERIFIED") from None
        if not isinstance(proof, dict) or proof.get("slot") != "qd01" or proof.get("serial") != "127.0.0.1:16001":
            raise DeploymentError("STATION_DEVICE_PROOF_INVALID")
        container = proof.get("container_id")
        if not isinstance(container, str) or not re.fullmatch(r"[0-9a-f]{64}", container) or (
                self.container_id is not None and self.container_id != container):
            raise DeploymentError("STATION_CONTAINER_CHANGED")
        if proof.get("uid") != self.station_uid:
            raise DeploymentError("ATTACH_NATIVE_UID_MISMATCH")
        stamp = proof.get("observed_at")
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 <= self.clock() - int(stamp * 1000) < 60000:
            raise DeploymentError("ATTACH_NATIVE_IDENTITY_UNVERIFIED")
        expiry = proof.get("expires_at")
        if type(expiry) not in (int, float) or not self.clock()/1000 < expiry <= stamp + 60:
            raise DeploymentError("ATTACH_NATIVE_IDENTITY_UNVERIFIED")
        self.proof_until = expiry
        return proof

    async def attach_station_account(self):
        async with self._registration:
            if not self.station_attached:
                await self._register_station_account()

    def _check_registration_active(self):
        if self._stop_task is not None or getattr(self, "_collector_stopping", False):
            raise DeploymentError("STATION_STOPPING")

    async def _register_station_account(self):
        self._check_registration_active()
        proof = await self.native_proof()
        self._check_registration_active()
        account = self.store.get_account_full("qd01")
        actor = "system:vm-station"
        wb = self.collector_reporting_settings.workbench_id
        suggestion = None
        if account is None or (not account.get("self_uid") and
                               json.loads(account.get("identity_json") or "{}").get("station_workbench") == wb):
            if self.capacity_file is not None:
                try:
                    suggestion = await register_capacity(self, proof, self.capacity_file)
                except (OSError, KeyError, TypeError, ValueError, CapacityEvidenceError) as exc:
                    raise DeploymentError("STATION_CAPACITY_EVIDENCE_INVALID") from exc
        if account is None or account["state"] not in ("running", "degraded"):
            # Re-read the original device after any slow capacity measurements
            # and before changing even the first account row.
            confirmed = await self.native_proof()
            if confirmed["container_id"] != proof["container_id"]:
                raise DeploymentError("STATION_CONTAINER_CHANGED")
            proof = confirmed
        self._check_registration_active()
        if account is None:
            if self.store.settings_get("seq.qidian") not in (None, 0):
                raise DeploymentError("STATION_SLOT_ALREADY_ALLOCATED")
            accounts = self.accounts
            if suggestion is not None:
                # Scope only the admission view. Use the same account service
                # implementation, Store, pressure guard, event stream and audit.
                # Other calls on the original service cannot consume this credit.
                accounts = copy(self.accounts)
                accounts._pool = SlotAdmissionPool(self.pool, suggestion.wsl_reserved_mb)
            try:
                account = await accounts.create({
                    "channel": "qidian", "label": "VM-LAN企点", "login": {"mode": "manual", "account": proof["uid"]},
                    "identity": {"station_workbench": wb},
                }, actor=actor)
            except ApiError as exc:
                if exc.code != "RESOURCE_EXHAUSTED" or exc.reason not in ("wsl_budget", "mem_pressure"):
                    raise
                raise DeploymentError("STATION_MEMORY_PRESSURE" if exc.reason == "mem_pressure" else
                                      "STATION_MEMORY_BUDGET_EXHAUSTED") from exc
        pending_owner = json.loads(account.get("identity_json") or "{}")
        if (account["id"] != "qd01" or account["channel"] != "qidian" or not account["enabled"] or account["deleted_ms"]
                or account.get("self_uid") not in (None, "", proof["uid"])
                or (not account.get("self_uid") and
                    (pending_owner.get("station_workbench"), pending_owner.get("login_account")) != (wb, proof["uid"]))
                or account.get("container_id") not in (None, "", proof["container_id"])
                or account.get("adb_serial") not in (None, "", proof["serial"])):
            raise DeploymentError("STATION_ATTACHMENT_OWNERSHIP_CONFLICT")
        if account["state"] in ("stopped", "disabled", "stopping", "error"):
            raise DeploymentError("STATION_ACCOUNT_NOT_REQUESTED")
        if self.capacity_file is not None and not account.get("self_uid"):
            pool = self.pool if suggestion is None else SlotAdmissionPool(self.pool, suggestion.wsl_reserved_mb)
            if not pool.can_add("qidian", exclude_account_id="qd01")[0]:
                raise DeploymentError("STATION_MEMORY_BUDGET_EXHAUSTED")
        if suggestion is not None:
            # Publishing the correction only after the real slot is charged
            # also keeps a crash between these two steps conservative.
            self.calibrator.apply(suggestion, source="auto")
        self.container_id = proof["container_id"]
        self.store.upsert_runtime("qd01", kind="redroid", container_id=self.container_id, adb_serial=proof["serial"],
                                  app_version=proof.get("app_version"), now_ms=self.clock())
        if account["state"] not in ("running", "degraded"):
            if account["state"] == "created":
                account = self.accounts.transition("qd01", "provisioning", desired_state="running")
            if account["state"] == "provisioning":
                account = self.accounts.transition("qd01", "starting")
            if self.clock()/1000 >= self.proof_until:
                raise DeploymentError("ATTACH_NATIVE_IDENTITY_UNVERIFIED")
            if account["state"] not in ("starting", "login_required", "logging_in"):
                raise DeploymentError("STATION_ACCOUNT_PHASE_INVALID")
            session = login_session_id()
            self.accounts.transition("qd01", "logging_in", login_session_id=session)
            self.accounts._login_succeeded("qd01", session, proof["uid"])
            self.store.insert_audit(kind="system", transport="system", actor=actor, action="account.external_login_observed",
                                    account_id="qd01", result_code="OK", detail={"identity_match": True}, now_ms=self.clock())
        elif not account.get("self_uid") or account.get("desired_state") != "running":
            raise DeploymentError("STATION_ATTACHMENT_NOT_REGISTERED")
        self.station_attached = True

    def hold_attachment(self, code):
        self._paused_account_jobs = tuple(
            self.scheduler.jobs.pop(name) for name in ("qidian_poll_all", "qidian_gaps_all")
        )
        self._waiting_for_identity = code == "ATTACH_NATIVE_IDENTITY_UNVERIFIED"

    async def _collector_recovery_tick(self):
        await super()._collector_recovery_tick()
        host = self.xunjia_v22_host
        if (not self._waiting_for_identity or self._stop_task is not None
                or not self._started or host is None or not host.active or time.monotonic() < self._next_identity_check):
            return
        from relay.gateway_paths import HEARTBEAT_SECONDS
        self._next_identity_check = time.monotonic() + HEARTBEAT_SECONDS
        try:
            await self.attach_station_account()
        except RuntimeError as exc:
            code = exc.args[0] if len(exc.args) == 1 and isinstance(exc.args[0], str) else ""
            if code == "STATION_STOPPING":
                return
            if code not in ATTACH_HOLDS:
                self._waiting_for_identity = False
                code = code if re.fullmatch(r"(?:STATION|EXTERNAL)_[A-Z_]+", code) else "STATION_ATTACHMENT_FAILED"
            host.errors["device:qd01"] = code
            return
        host = self.xunjia_v22_host
        if self._stop_task is not None or host is None or not host.active:
            return
        for job in self._paused_account_jobs:
            self.scheduler.register(job.name, job.interval_s, job.fn, run_immediately=job.run_immediately, timeout_s=job.timeout_s)
        self._paused_account_jobs = ()
        self._waiting_for_identity = False
        host.errors.pop("device:qd01", None)
        # The SDK must produce its own live observation and directory revision.
        host._presence_wake.set()

    async def calib_tick(self):
        if self.capacity_file is None:
            return await super().calib_tick()
        # This VM owns an external device. An absent DB row, and even a failed
        # physical inspection, cannot establish five minutes of an idle host.
        try:
            device = await self._containers.inspect("qtrade-qd01")
        except (OSError, RuntimeError, ValueError):
            device = None
        if device is not None and not device.running:
            return await super().calib_tick()
        if device is not None:
            self.calibrator.note_running_count(1)
        else:
            self.calibrator.zero_account_since_ms = None
        self.calibrator.check_drift()

    async def _xunjia_institution_presence(self, row):
        install_claim_replay(self.xunjia_v22_host)
        install_command_admission(self.xunjia_v22_host, self)
        if not self.station_attached:
            return {"state": "offline", "code": "ATTACH_NATIVE_IDENTITY_UNVERIFIED"}
        if (row["id"], row["channel"], row.get("self_uid")) != ("qd01", "qidian", self.station_uid):
            return {"state": "offline", "code": "STATION_SLOT_MISMATCH"}
        try:
            proof = await self.native_proof()
        except Exception as error:
            # The general institution host caches an unknown result. This
            # single-account station must withdraw its last positive observation.
            self.proof_until = 0.0
            code = "STATION_NATIVE_UID_MISMATCH" if error.args == ("ATTACH_NATIVE_UID_MISMATCH",) else "ATTACH_NATIVE_IDENTITY_UNVERIFIED"
            return {"state": "offline", "code": code}
        return {"state": "online", "self_uid": proof["uid"], "code": "NATIVE_PRESENCE_CONFIRMED"}

    async def _configure_xunjia_v22(self):
        await super()._configure_xunjia_v22()
        host = self.xunjia_v22_host
        install_claim_replay(host)
        install_command_admission(host, self)
        if host is not None and host is not self._guarded_host:
            original_online = host.online
            # The SDK normally retains a positive check for 60 s from polling.
            # Preserve every SDK guard and narrow it to the native event's own expiry.
            def online(slot, uid):
                return self.clock()/1000 < self.proof_until and original_online(slot, uid)
            host.online = online
            self._guarded_host = host

    def _select_qidian_accounts(self):
        host = self.xunjia_v22_host
        if host is None:
            return [], "host_unavailable"
        if not host.online("qd01", self.station_uid):
            return [], "online_unverified"
        accounts = [account for account in super().running_qidian_accounts()
                    if (account.id, account.self_uid) == ("qd01", self.station_uid)]
        return accounts, None if accounts else "account_not_eligible"

    def running_qidian_accounts(self):
        return self._select_qidian_accounts()[0]

    async def qidian_poll_all(self):
        await self.qidian_full_poll.run()

    async def _observe_send_account(self, account):
        return await self._xunjia_institution_presence({"id": account.id, "channel": account.channel, "self_uid": account.self_uid})

    def _wire_accounts(self, adb_backend, unwired_sender):
        super()._wire_accounts(adb_backend, unwired_sender)
        if self.business_ui_factory is not None:
            self.qidian_ui._adb = self.business_ui_factory(self._containers)
        # AgentApp normally treats injected ADB as a fake. Use the original,
        # guarded, bound UI method on the authorized external device backend.
        self.adapters["qidian"] = StationQidianAdapter(
            self.poller, sender=self.qidian_ui.send, store=self.store, observe=self._observe_send_account)

    def _initialize_reporting(self):
        self.oss_start_error = ""
        self.collector_reporting_settings = DeploymentReportingSettings(self.store, self.vault, seed=self.reporting_seed)
        self.xunjia_v22_host = None
        self.scheduler.register("collector_reporting_recovery", 5, self._collector_recovery_tick)


STATION_JOBS = frozenset({
    "collector_reporting_recovery", "qidian_poll_all", "qidian_gaps_all",
    "outbox_ws_retention", "disk_watermark", "retention_cleanup", "db_backup", "jobs_reclaimer",
    "monitor_sample", "pool_calibrate_drift", "dockerd_probe",
})


def build_station(cfg, station, data, credentials, *, device_options, attach, business_ui_factory=None):
    if not ipaddress.ip_address(cfg.api.bind).is_loopback:
        raise DeploymentError("STATION_LOOPBACK_API_REQUIRED")
    if not re.fullmatch(r"[0-9]{5,20}", station["expected_uid"]):
        raise DeploymentError("STATION_EXPECTED_UID_INVALID")
    if os.environ.get("QTRADE_WECHAT_CAPTURE_GRANTS"):
        raise DeploymentError("STATION_WECHAT_CAPTURE_UNSUPPORTED")
    seed = deployment_seed(station, credentials)
    db = data / "agent.db"
    check_database(db, station)
    cfg, options = device_options(cfg, accounts_dir=cfg.runtime.accounts_dir)
    agent = StationApp(cfg, db_path=str(db), data_dir=str(data), reporting_seed=seed, expected_uid=station["expected_uid"],
                       device_probe=attach, business_ui_factory=business_ui_factory, capacity_file=station.get("capacity_file"),
                       winagent_token="", winagent_base_url="http://127.0.0.1:1", **options).open()
    from station_ui_coordination import setup_station_ui
    setup_station_ui(agent, station)
    for name in agent.scheduler.jobs.keys() - STATION_JOBS:
        del agent.scheduler.jobs[name]
    api = agent.create_api()
    # This station is managed by its device unit. Keep the native read/API
    # authorizers, and leave message submission to the signed collector path.
    api.router.routes[:] = [
        route for route in api.router.routes
        if "GET" in getattr(route, "methods", ())
        or route.path in ("/api/v1/events", "/api/v1/settings/ossbox/test")
    ]

    @asynccontextmanager
    async def lifespan(app):
        try:
            hold = ""
            try:
                await agent.attach_station_account()
            except RuntimeError as exc:
                if len(exc.args) != 1 or exc.args[0] not in ATTACH_HOLDS:
                    raise
                hold = exc.args[0]
                # The workbench may announce itself with no eligible account.
                # Retained local rows cannot trigger login, polling, or intake.
                agent.hold_attachment(hold)
                logging.getLogger(__name__).warning("%s", hold)
            await agent.start(recover=False)
            host = agent.xunjia_v22_host
            if not isinstance(host, InstitutionCollectorHost) or not host.active:
                raise DeploymentError("STATION_INSTITUTION_HOST_NOT_ACTIVE")
            if not agent.station_attached:
                host.errors["device:qd01"] = hold
            if agent.ui_coordination is not None:
                await agent.ui_coordination.start()
            yield
        finally:
            try:
                if agent.ui_coordination is not None:
                    await agent.ui_coordination.stop()
            finally:
                await _stop_until_complete(agent)

    api.router.lifespan_context = lifespan
    return agent, api


def main():
    import uvicorn
    from business_ui import BusinessUiAdb
    from external_slot import attach_existing_slot, external_device_options

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--station", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    cfg = load_config(str(args.config))
    with args.station.open("rb") as stream:
        station = tomllib.load(stream)["station"]
    logging.basicConfig(level=logging.INFO)
    with station_lock(args.data):
        agent, api = build_station(cfg, station, args.data, Path(os.environ["CREDENTIALS_DIRECTORY"]),
                                   device_options=external_device_options, attach=attach_existing_slot, business_ui_factory=BusinessUiAdb)
        server = uvicorn.Server(uvicorn.Config(api, host=cfg.api.bind, port=cfg.api.port, ws=cfg.api.ws_impl))
        install_log_masking()

        async def shutdown():
            await _stop_until_complete(agent)
            server.should_exit = True

        agent.shutdown_hook = shutdown
        server.run()
        if not server.started:
            raise DeploymentError("STATION_STARTUP_FAILED")


if __name__ == "__main__":
    main()
