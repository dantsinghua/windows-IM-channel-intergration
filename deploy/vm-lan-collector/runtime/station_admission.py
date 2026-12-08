"""Keep a verified, not-yet-dispatched Qidian source in its original 2.2.32 ledger."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass
import json
from hashlib import sha256

from qtrade_agent.bus import qidian_claim
from relay.protocol import ProtocolError
from server.file_gateway_transport import CollectorNotReady
from station_intake_prefix import install_intake_prefix


WAITING = "station-native-identity-before-dispatch"
CLAIMED = "native-execution-claimed"
# The frozen private UI gives its final checked tap a three-second transport timeout.
FINAL_TAP_SECONDS = 3
# Observed normal account-search, target recheck, draft and tap take 28–45 s.
# Ask the approved UI worker for a fresh witness before handing off a new send.
PREPARE_WINDOW_SECONDS = 40


@dataclass
class Attempt:
    fingerprint: str
    stack: ExitStack
    fresh: bool = False
    probe_reason: str = "preflight-ineligible"
    claimed: bool = False
    port_entered: bool = False
    confirmed_zero: bool = False
    held_committed: bool = False


def install_command_admission(institution, agent):
    if institution is None or getattr(institution, "_station_admission", False):
        return
    make_host = institution._make_host
    def make(row):
        host = make_host(row)
        if row["channel"] == "qidian":
            guard_account(host, agent)
        return host
    institution._make_host = make
    for host in tuple(institution.hosts.values()):
        if host.ledger.binding.channel == "qidian":
            guard_account(host, agent)
    institution._station_admission = True


def guard_account(host, agent):
    ledger = host.ledger
    if getattr(ledger, "_station_admission", False):
        return
    execute, record = ledger.execute, ledger._record
    watermark, reconcile = ledger._watermark_failure, ledger.reconcile
    settle_expired, cancel = ledger.settle_expired, ledger.cancel
    port_send = host.port.native_send
    current = ContextVar("station_first_native_dispatch", default=None)
    waiting = False
    observations = deque(maxlen=32)

    def observe(reason, command, required=None):
        now = ledger.clock()
        observations.append(dict(at=now, reason=reason, command_ref=sha256(command["command_id"].encode()).hexdigest()[:12],
            signed_remaining_s=round(command["expires_at"]-now, 3), proof_remaining_s=round(max(0,agent.proof_until-now),3),
            required_proof_s=required))
        host.progress["admission_observations"] = list(observations)

    def prepare():
        nonlocal waiting
        waiting = True
        coordinator = agent.ui_coordination
        if coordinator is not None:
            coordinator.request_prepare(min_valid_s=PREPARE_WINDOW_SECONDS)

    def prior_bus_entry(command):
        slot, key = host.port.account_id, command["command_id"]
        return bool(host.store.qidian_claims(slot, key)) or host.store.idem_get(slot, key) is not None

    def original_row(db, command, fingerprint):
        row = db.execute("SELECT * FROM rx_command WHERE scope=? AND command_id=?",
                         (ledger.scope, command["command_id"])).fetchone()
        ledger._check(row, fingerprint)
        if row and json.loads(row["command_json"]).get("transport") != command["transport"]:
            raise ProtocolError("ORIGINAL_REPLY_ROUTE_CONFLICT")
        return row

    def recover_bus_outcome(command):
        """Recover prior execution evidence without entering execute or asserting a new native claim."""
        if not host.port._private(command):
            return None
        fp = ledger._fingerprint(command)
        with ledger._db() as db:
            row = original_row(db, command, fp)
            if row and row["status"] != "held":
                return None
        if not prior_bus_entry(command):
            return None
        # A write transaction serializes the restorations and the original
        # native-claim write. Do not wait on a live account's native lock:
        # cancel must still be free to install its tombstone immediately.
        with ledger._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = original_row(db, command, fp)
            if row and row["status"] != "held":
                return None
            tomb = db.execute("SELECT fingerprint FROM rx_tombstone WHERE scope=? AND command_id=?",
                              (ledger.scope, command["command_id"])).fetchone()
            ledger._check(tomb, fp)
            slot, cid = host.port.account_id, command["command_id"]
            rows = host.store.qidian_claims(slot, cid)
            originals = [r for r in rows if r["op"] == "send_text" and
                         r["origin_actor"] == qidian_claim.actor_for(command, slot, r["identity_epoch"])]
            if rows and not originals:
                raise ProtocolError("ORIGINAL_BUS_COMMAND_IDENTITY_CONFLICT")
            key = host.store.idem_get(slot, cid)
            same_epoch_key = key and (not originals or any(r["identity_epoch"] == key["identity_epoch"] for r in originals))
            if same_epoch_key and (key["op"] != "send_text" or key["args_hash"] != host.port._args_hash(command)):
                raise ProtocolError("ORIGINAL_BUS_COMMAND_IDENTITY_CONFLICT")
            outcome = host.port.native_reconcile(dict(command))
            status, reason = outcome["status"], outcome["evidence"]
            if status not in ("sent", "failed", "cancelled", "unknown") or not isinstance(reason, str) or not reason:
                raise ProtocolError("ORIGINAL_BUS_RESULT_INVALID")
            if status == "sent":
                ledger._native_mapping(db, command, outcome)
            return record(db, command, fp, status, reason)

    def checked_expired(command):
        outcome = recover_bus_outcome(command)
        return outcome if outcome is not None else settle_expired(command)

    def checked_cancel(command):
        # If the prior action exists, first restore its actual result. The
        # regular cancel still records its tombstone and control watermark.
        recover_bus_outcome(command)
        return cancel(command)

    def require_live(attempt, command):
        cause = ("worker-generation-changed" if not host.owns_generation() else
                 "signed-expired" if command["expires_at"] <= ledger.clock() else
                 "seat-changed" if not host.claim_permitted(command) else None)
        if cause is not None:
            observe(cause, command)
            raise CollectorNotReady("NATIVE_INTAKE_NOT_READY")
        required = FINAL_TAP_SECONDS if agent.ui_coordination is None else min(
            PREPARE_WINDOW_SECONDS, max(FINAL_TAP_SECONDS, command["expires_at"] - ledger.clock()))
        cause = (attempt.probe_reason if not attempt.fresh else "native-not-online" if not host.online_guard() else
                 "proof-window-short" if agent.proof_until - ledger.clock() <= required else None)
        if cause is not None:
            observe(cause, command, round(required, 3))
            prepare()
            raise CollectorNotReady("NATIVE_INTAKE_NOT_READY")

    def verified_now(command):
        if not host.owns_generation():
            return False, "worker-generation-changed"
        if not host.online_guard():
            return False, "native-not-online"
        if not host.claim_permitted(command):
            return False, "seat-changed"
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            return False, "wrong-worker-thread"
        row = {"id": host.port.account_id, "channel": "qidian", "self_uid": host.ledger.binding.account_uid}
        observation = agent._xunjia_institution_presence(row)
        try:
            future = asyncio.run_coroutine_threadsafe(observation, host.loop)
        except RuntimeError:
            observation.close()
            return False, "event-loop-unavailable"
        try:
            value = future.result(timeout=16)
            return value.get("state") == "online" and value.get("self_uid") == row["self_uid"], "native-probe-unverified"
        except TimeoutError:
            future.cancel()
            return False, "native-probe-timeout"

    def checked_watermark(db, command, fingerprint):
        outcome = watermark(db, command, fingerprint)
        attempt = current.get()
        if outcome is None and attempt is not None and attempt.fingerprint == fingerprint and not host.claim_permitted(command):
            # This hook in execute follows the SDK's previous-result, epoch and
            # cancellation checks. It is never used to downgrade a prior claim.
            return record(db, command, fingerprint, "cancelled", "account-selection-changed")
        return outcome

    def checked_record(db, command, fingerprint, status, evidence):
        nonlocal waiting
        attempt = current.get()
        if attempt is not None and attempt.fingerprint == fingerprint:
            if status == "pending" and evidence == CLAIMED:
                require_live(attempt, command)
                coordinator = agent.ui_coordination
                if coordinator is not None and not attempt.stack.enter_context(coordinator.foreground_sync()):
                    observe("foreground-busy", command)
                    prepare()
                    raise CollectorNotReady("NATIVE_INTAKE_NOT_READY")
                require_live(attempt, command)
                written = record(db, command, fingerprint, status, evidence)
                waiting = False
                attempt.claimed = True
                observe("native-claim", command)
                return written
            if status == "failed" and evidence == WAITING and attempt.confirmed_zero and attempt.claimed and not attempt.port_entered:
                row = db.execute("SELECT fingerprint,status,evidence FROM rx_command WHERE scope=? AND command_id=?",
                                 (ledger.scope, command["command_id"])).fetchone()
                if row is not None and tuple(row) == (fingerprint, "pending", CLAIMED) and not prior_bus_entry(command):
                    written = record(db, command, fingerprint, "held", WAITING)
                    attempt.held_committed = True
                    return written
                raise CollectorNotReady("NATIVE_INTAKE_NOT_READY")
        return record(db, command, fingerprint, status, evidence)

    def entering_port(command):
        attempt = current.get()
        if attempt is not None:
            attempt.port_entered = True
        return port_send(command)

    def checked_execute(command, native_send):
        if native_send != host._send or not host.port._private(command):
            return execute(command, native_send)
        prior = recover_bus_outcome(command)
        if prior is not None:
            return prior
        fingerprint = ledger._fingerprint(command)
        with ledger._db() as db:
            row = db.execute("SELECT fingerprint,status FROM rx_command WHERE scope=? AND command_id=?",
                             (ledger.scope, command["command_id"])).fetchone()
            ledger._check(row, fingerprint)
            unclaimed = row is None or row["status"] == "held"
            eligible = unclaimed and ledger._unclaimed_query(db, command, fingerprint)["status"] == "pending"
        if not unclaimed:
            if row["status"] in ("pending", "unknown") and prior_bus_entry(command):
                return reconcile(command, host.port.native_reconcile)
            return execute(command, native_send)
        with ExitStack() as stack:
            attempt = Attempt(fingerprint, stack)
            if eligible and command["expires_at"] > ledger.clock():
                attempt.fresh, attempt.probe_reason = verified_now(command)
            token = current.set(attempt)
            try:
                def send(signed):
                    # The SDK committed pending before invoking this callback.
                    # A process crash from here is unresolved and is never retried.
                    if not host.claim_permitted(signed):
                        return {"status": "cancelled", "evidence": "account-selection-changed"}
                    if signed["expires_at"] <= ledger.clock():
                        return {"status": "failed", "evidence": "command-expired-before-execution"}
                    if not host.online_guard():
                        result = {"status": "failed", "evidence": "collector-account-offline"}
                    else:
                        try:
                            result = native_send(signed)
                        except CollectorNotReady:
                            if attempt.port_entered:
                                raise
                            result = {"status": "failed", "evidence": "collector-account-offline"}
                    if (not attempt.port_entered and attempt.claimed and result ==
                            {"status": "failed", "evidence": "collector-account-offline"}):
                        # Only this same live stack can establish that the
                        # original port, Bus, and device were never entered.
                        attempt.confirmed_zero = True
                        return {"status": "failed", "evidence": WAITING}
                    return result
                result = execute(command, send)
                if attempt.held_committed:
                    observe("proof-lost-before-port", command)
                    stack.close()
                    prepare()
                    raise CollectorNotReady("NATIVE_INTAKE_NOT_READY")
                if result.get("evidence") == "local-control-awaiting-application":
                    observe("local-control-pending", command)
                    raise CollectorNotReady("NATIVE_INTAKE_NOT_READY")
                if result.get("evidence") == "qtrade-native-signed-lifetime-insufficient-before-send":
                    observe("native-signed-window-insufficient", command)
                return result
            finally:
                current.reset(token)

    def checked_reconcile(command, native_reconcile):
        prior = recover_bus_outcome(command)
        if prior is not None:
            return prior
        result = reconcile(command, native_reconcile)
        if result.get("status") == "pending" and result.get("evidence") == "native-echo-classification-held":
            with ledger._db() as db:
                row = db.execute("SELECT status,evidence,fingerprint FROM rx_command WHERE scope=? AND command_id=?",
                                 (ledger.scope, command["command_id"])).fetchone()
            if row and tuple(row) == ("held", WAITING, ledger._fingerprint(command)):
                return {**result, "evidence": WAITING}
        return result

    # CollectorNotReady preserves the source but ends this worker tick. Keep
    # terminal commands ahead of waiting ones, even at the transport batch
    # bound, without reordering two commands that could still be dispatched.
    adapter = host.bridge.adapters["oss"]
    install_intake_prefix(host)
    pending, inputs = adapter.store.pending, host.bridge._oss_inputs
    def settlement_order(rows, envelope_of):
        if not waiting or len(rows) < 2:
            return rows
        with ledger._db() as db:
            def priority(row):
                env = envelope_of(row)
                if env["kind"] != "command":
                    return 0
                cmd = env["payload"]
                if cmd["expires_at"] <= ledger.clock():
                    return 0
                old = db.execute("SELECT status FROM rx_command WHERE scope=? AND command_id=?",
                                 (ledger.scope, cmd["command_id"])).fetchone()
                if old and old[0] != "held":
                    return 0
                try:
                    known = ledger._unclaimed_query(db, cmd, ledger._fingerprint(cmd))
                    if known["status"] != "pending" or not host.claim_permitted(cmd):
                        return 0
                except (KeyError, ValueError):
                    return 0  # Let the SDK classify the original, unmodified source.
                if cmd.get("kind") != "manual_send" and db.execute(
                        "SELECT 1 FROM rx_inbound_event WHERE scope=? AND peer_id=? AND "
                        "(source_seq IS NULL OR source_seq>?) LIMIT 1",
                        (ledger.scope, cmd["peer_id"], cmd.get("source_watermark"))).fetchone():
                    return 0
                return 1
            return sorted(rows, key=priority)
    def pending_in_order(stream, *, limit=None, prioritize_control=False):
        if not waiting or stream != adapter.stream:
            return pending(stream, limit=limit, prioritize_control=prioritize_control)
        ordered = settlement_order(pending(stream, prioritize_control=prioritize_control), lambda row: row["envelope"])
        return ordered if limit is None else ordered[:limit]
    def inputs_in_order(limit, errors):
        return settlement_order(inputs(limit, errors), lambda item: item[0])

    ledger._record, ledger._watermark_failure = checked_record, checked_watermark
    ledger.execute, ledger.reconcile = checked_execute, checked_reconcile
    ledger.settle_expired, ledger.cancel = checked_expired, checked_cancel
    host.port.native_send = entering_port
    adapter.store.pending, host.bridge._oss_inputs = pending_in_order, inputs_in_order
    ledger._station_admission = True
