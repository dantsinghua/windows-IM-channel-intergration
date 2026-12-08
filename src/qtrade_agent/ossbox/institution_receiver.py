"""Collector-owned specialisations of the pinned 2.2.22 file-gateway runtime."""
from contextvars import ContextVar
import json
import math
import re
import time
from collections import deque

from relay.collector_bridge import CollectorBridge
from relay.file_gateway import FileGatewayError
from relay.gateway_paths import CONTRACT
from relay.protocol import EnvelopeExpired, ProtocolError, canonical, digest
from server.file_gateway_transport import CollectorNotReady, FileGatewayTransport, publication_network_error
from server.institution_transport import InstitutionTransport
from server.receiver_ledger import ContextShapeError, ReceiverLedger, account_lock
from .account_claims import ClaimLivenessMixin
from .institution_recovery import CommandRecovery


class QidianTransport(ClaimLivenessMixin, InstitutionTransport):
    def _poll_pending(self, limit, control_intake):
        if not control_intake:
            return super()._poll_pending(limit, control_intake)
        rows = self.store.pending(self.stream)
        with self.store.db() as db:
            conflicts = {row[0] for row in db.execute("""SELECT token FROM tx_source WHERE scope=? AND stream=?
                AND acked=0 AND reason='CONTEXT_IDENTITY_CONFLICT'""", (self.store.scope, self.stream))}
        if conflicts:
            self.background_errors["context"] = {"code":"CONTEXT_IDENTITY_CONFLICT","count":len(conflicts)}
        priority = {"session_reset": 0, "cancel": 1, "manifest": 2, "query": 3, "command": 4}
        controls, queues = [], {}
        for row in rows:
            if row["kind"] == "command":
                peer = row["envelope"]["payload"]["peer_id"]
                queues.setdefault(peer, deque()).append(row)
            else:
                controls.append(row)
        controls.sort(key=lambda row: priority.get(row["kind"], 5))
        peers = deque(queues)
        last_peer = getattr(self, "_last_poll_peer", None)
        if last_peer in queues:
            peers.rotate(-peers.index(last_peer)-1)
        def fair_order():
            yield from controls
            while peers:
                peer = peers.popleft()
                yield queues[peer].popleft()
                if queues[peer]:
                    peers.append(peer)
        result = []
        for row in fair_order():
            if row["source_token"] in conflicts:
                continue
            env = row["envelope"]
            try:
                self.codec._validate(env, allow_expired=row["kind"] == "command")
            except EnvelopeExpired:
                if row["kind"] != "command":
                    self.ack(row["source_token"], reason="ENVELOPE_EXPIRED")
                    continue
                raise
            result.append(row)
            if len(result) == limit:
                break
        return result

    def poll(self, limit=50, *, control_intake=False, allow_pending_intake=False):
        if not control_intake:
            return super().poll(limit, control_intake=False, allow_pending_intake=allow_pending_intake)
        with self._control_poll_scope():
            rows = FileGatewayTransport.poll(self, limit, control_intake=True)
        business = []
        for row in rows:
            self._require_ready()
            env, token = row["envelope"], row["source_token"]
            if env["kind"] != "manifest":
                business.append(row)
                continue
            payload = env["payload"]
            try:
                self.codec._validate(env)
                if payload.get("contract") != CONTRACT:
                    raise ProtocolError("PATH_MANIFEST_VERSION_UNSUPPORTED")
                if payload.get("op") == "data_ack":
                    self._accept_ack(payload)
                elif self.manifest_handler:
                    self.manifest_handler(env)
                else:
                    raise ProtocolError("PATH_MANIFEST_HANDLER_UNAVAILABLE")
            except EnvelopeExpired:
                self.ack(token, reason="ENVELOPE_EXPIRED")
                continue
            except ProtocolError as exc:
                reason = str(exc)
                if reason == "CONTEXT_IDENTITY_CONFLICT":
                    with self.store.db() as db:
                        db.execute("UPDATE tx_source SET reason=? WHERE scope=? AND token=? AND acked=0",
                                   (reason,self.store.scope,token))
                    self.background_errors["context"] = {"code":reason,"at":self.clock()}
                    continue
                if reason == "PATH_ACK_INVALID":
                    self._reject_ack(token)
                    continue
                if isinstance(exc, ContextShapeError) or reason == "CONTEXT_SUPERSEDED":
                    self.ack(token, reason=reason)
                    continue
                raise
            self.ack(token)
        for key, operation in (("data_ack", self._flush_acks), ("data_retry", self.retry_data)):
            self._require_ready()
            try:
                operation()
                self.background_errors.pop(key, None)
            except (OSError, FileGatewayError) as exc:
                self.background_errors[key] = {"code":getattr(exc,"code",type(exc).__name__),"at":self.clock()}
        for row in reversed(business):
            if row["kind"] == "command":
                self._last_poll_peer = row["envelope"]["payload"]["peer_id"]
                break
        return business

    def verified_pending(self, token, env):
        with self.store.db() as db:
            stored = db.execute("""SELECT m.fingerprint,m.data FROM tx_source s JOIN tx_message m
                ON s.scope=m.scope AND s.kind=m.kind AND s.id=m.id
                WHERE s.scope=? AND s.stream=? AND s.token=? AND m.acked=0""",
                (self.store.scope, self.stream, token)).fetchone()
        fingerprint = digest({k: v for k, v in env.items() if k not in ("created_at", "expires_at", "transport_replay")})
        return bool(stored and stored["fingerprint"] == fingerprint and json.loads(stored["data"]) == env)

    def _queue_publication(self, data):
        if data["kind"] != "receipt":
            return super()._queue_publication(data)

        # Publication and retention use this same reentrant process/file lock.
        with self._replicas.lock():
            with self.store.db() as db:
                old = db.execute("SELECT data FROM tx_publication WHERE scope=? AND id=? AND route=?",
                                 (self.store.scope, data["message_id"], self.route)).fetchone()
            if old:
                previous = json.loads(old["data"])
                keys = ("owner_user_id", "account_uid", "workbench_id", "kind", "payload", "command_id")
                if any(previous.get(key) != data.get(key) for key in keys):
                    raise ProtocolError("RECEIPT_IDENTITY_CONFLICT")
                return
            return super()._queue_publication(data)

    def flush_original_receipt(self, message_id):
        """Publish only this corrected original receipt from its own journal."""
        self._require_ready()
        with self._replicas.lock():
            with self.store.db() as db:
                row = db.execute("""SELECT data FROM tx_publication WHERE scope=? AND route=? AND id=?
                                    AND uploaded=0 AND json_extract(data,'$.kind')='receipt'""",
                                 (self.store.scope, self.route, message_id)).fetchone()
            if row:
                data = json.loads(row[0])
                if self.store.body_expired(data):
                    return
                if data["expires_at"] <= self.clock():
                    data.update(created_at=self.clock(), expires_at=self.clock()+self.envelope_ttl)
                self._publish(data, self.store.packet(message_id, data, self.codec))
                with self.store.db() as db:
                    db.execute("UPDATE tx_publication SET uploaded=1 WHERE scope=? AND route=? AND id=?",
                               (self.store.scope,self.route,message_id))


_staging = ContextVar("qidian_staged_out", default=None)


class ClaimAwareReceiverLedger(ReceiverLedger):
    def session_reset(self, payload, **kwargs):
        from relay.protocol import validate_session_reset

        validate_session_reset(payload, self.binding)
        check = getattr(self, "context_permitted", None)
        if callable(check) and not check(payload.get("context_id")):
            raise ProtocolError("SESSION_RESET_CONTEXT_RETIRED")
        return super().session_reset(payload, **kwargs)


class QidianReceiverLedger(ClaimAwareReceiverLedger):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS rx_action_time(scope TEXT, native_id TEXT,
                occurred_at REAL NOT NULL, proof_source TEXT NOT NULL, PRIMARY KEY(scope,native_id))""")

    def activate_context(self, context_id, version, **kwargs):
        with self._account_lock():
            with self._db() as db:
                current = db.execute("SELECT * FROM rx_context WHERE scope=?", (self.scope,)).fetchone()
            if current and current["version"] == version and current["context_id"] != context_id:
                raise ProtocolError("CONTEXT_IDENTITY_CONFLICT")
            return super().activate_context(context_id, version, **kwargs)

    def _native_mapping(self, db, command, outcome):
        if command.get("business_version") != "2.2" or not re.fullmatch(r"[0-9]{5,20}", command["peer_id"]):
            return super()._native_mapping(db, command, outcome)
        native = outcome.get("native_id")
        stamp = outcome.get("executed_at")
        evidence = outcome.get("evidence")
        if (not isinstance(native, str) or not native or len(native) > 512 or "\0" in native
                or type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0):
            raise ProtocolError("NATIVE_ACTION_PROOF_INCOMPLETE")
        rows = db.execute("""SELECT n.*,t.occurred_at,t.proof_source FROM rx_native n
                          LEFT JOIN rx_action_time t USING(scope,native_id)
                          WHERE n.scope=? AND (n.command_id=? OR n.native_id=?)""",
                          (self.scope, command["command_id"], native)).fetchall()
        if rows:
            if len(rows) != 1 or (rows[0]["native_id"], rows[0]["command_id"], rows[0]["peer_id"],
                    rows[0]["occurred_at"], rows[0]["proof_source"]) != (
                        native, command["command_id"], command["peer_id"], stamp, evidence):
                raise ProtocolError("NATIVE_ACTION_MAPPING_CONFLICT")
            return
        super()._native_mapping(db, command, outcome)
        db.execute("INSERT INTO rx_action_time VALUES(?,?,?,?)", (self.scope, native, stamp, evidence))

    def _record(self, db, command, fingerprint, status, evidence):
        if status == "held":
            old = db.execute("SELECT status,fingerprint,evidence FROM rx_command WHERE scope=? AND command_id=?",
                             (self.scope,command["command_id"])).fetchone()
            self._check(old, fingerprint)
            if old and old["status"] == status and old["evidence"] == evidence:
                return self._result(db, command, status, evidence)
        return super()._record(db, command, fingerprint, status, evidence)

    def _result(self, db, command, status, evidence):
        result = super()._result(db, command, status, evidence)
        if status == "sent" and result.get("native_id"):
            row = db.execute("SELECT occurred_at FROM rx_action_time WHERE scope=? AND native_id=?",
                             (self.scope, result["native_id"])).fetchone()
            if row and row[0] is not None:
                if self._conflicted(command):
                    result.pop("native_id", None)
                    result.update(status="unknown", evidence="qidian-native-action-conflict")
                    return result
                result["executed_at"] = row[0]
        return result

    def _conflicted(self, command):
        read = getattr(self, "action_conflict", None)
        return callable(read) and read(command) is True

    def command_for_native(self, native_id, peer_id):
        with self._db() as db:
            return self._bound_command(db, native_id, peer_id)

    def _bound_command(self, db, native_id, peer_id):
        row = db.execute("""SELECT c.command_json FROM rx_native n JOIN rx_command c USING(scope,command_id)
            JOIN rx_action_time a USING(scope,native_id) WHERE n.scope=? AND n.native_id=? AND n.peer_id=?
            AND c.status='sent'""", (self.scope,native_id,peer_id)).fetchone()
        if row:
            command = json.loads(row[0])
            # A later competing action cannot steal or erase an assignment
            # already committed on this receiver. New claims still require
            # bidirectional uniqueness before _native_mapping can run.
            if command.get("owner_user_id") == self.binding.owner_user_id:
                return command["command_id"]
        return None

    def settle_expired(self, command):
        fingerprint = self._fingerprint(command)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM rx_command WHERE scope=? AND command_id=?",
                             (self.scope, command["command_id"])).fetchone()
            self._check(row, fingerprint)
            if row and json.loads(row["command_json"]).get("transport") != command.get("transport"):
                raise ProtocolError("ORIGINAL_REPLY_ROUTE_CONFLICT")
            if not row or row["status"] == "held":
                outcome = self._unexecuted_failure(db, command, fingerprint)
                if outcome is None:
                    raise ProtocolError("EXPIRY_NOT_ESTABLISHED")
                return outcome
            if row["status"] in ("sent", "failed", "cancelled"):
                return self._result(db, command, row["status"], row["evidence"])
        return None

    def stage_out(self, data, wait_seconds):
        data = dict(data)
        data.pop("source_command_id", None)
        native = data.get("ext_msg_id") or data.get("source_message_id")
        with self._db() as db:
            original = self._bound_command(db, native, data["peer_id"])
            if original and data.get("role") in (None, "human"):
                # Existing journals may retain a human hint in their signed
                # fingerprint. Replay it for source comparison only. The SDK
                # still compares every other immutable native field.
                prior = db.execute("SELECT json_extract(data,'$.role') FROM rx_deferred WHERE scope=? AND event_id=?",
                                   (self.scope,data["event_id"])).fetchone()
                if prior and prior[0] == "human":
                    data["role"] = "human"
                else:
                    data.pop("role", None)
                data["source_command_id"] = original
        token = _staging.set((self, data))
        try:
            return super().stage_out(data, wait_seconds)
        finally:
            _staging.reset(token)

    def outbound_fact(self, data):
        if data.get("role") != "human":
            return data
        native = data.get("ext_msg_id") or data.get("source_message_id")
        original = self.command_for_native(native, data.get("peer_id"))
        if not original:
            return data
        if data.get("source_command_id") not in (None, original):
            raise ProtocolError("NATIVE_ACTION_MAPPING_CONFLICT")
        return {**{k:v for k,v in data.items() if k != "role"}, "source_command_id":original}

    def frozen_out(self, event_id):
        return self.outbound_fact(super().frozen_out(event_id))

    def _peer_commands(self, db, peer):
        staged = _staging.get()
        if staged and staged[0] is self and staged[1]["peer_id"] == peer:
            # During stage_out the SDK uses this list only to infer native event attribution.
            return ()
        return super()._peer_commands(db, peer)

    def _manual_barrier(self, db, peer, event_id):
        staged = _staging.get()
        if staged and staged[0] is self and staged[1]["event_id"] == event_id:
            event = staged[1]
            native = event.get("ext_msg_id") or event.get("source_message_id")
            original = self._bound_command(db, native, peer)
            if original:
                # SDK.stage_out serializes this very dictionary after this hook,
                # inside the same BEGIN IMMEDIATE as the mapping check.
                event["source_command_id"] = original
            # A native out alone does not request a platform takeover.
            return
        return super()._manual_barrier(db, peer, event_id)

    def _inferred_fence(self, db, event_id):
        row = db.execute("""SELECT d.peer_id,e.fence_id,e.version,d.data,o.fingerprint
            FROM rx_event_fence e JOIN rx_deferred d USING(scope,event_id)
            JOIN rx_replica_owner o USING(scope,event_id)
            WHERE e.scope=? AND e.event_id=? AND o.owner=?""",
            (self.scope, event_id, self.binding.owner_user_id)).fetchone()
        if row:
            peer, fence, version, body, fingerprint = row
            fact = json.loads(body)
            if (fact.get("direction") == "out" and fact.get("peer_id") == peer
                    and fact.get("event_id") == event_id and not fact.get("source_command_id")
                    and fingerprint == digest({k: v for k, v in fact.items() if k != "source_command_id"})
                    and fence == "manual-" + digest([self.scope, peer, event_id])):
                return peer, fence, version

    def _retire_inferred_fences(self, db):
        # Preserve the original event-to-fence audit and control watermark shared with cancels.
        rows = db.execute("""SELECT f.peer_id,f.fence_id,f.version,e.event_id
            FROM rx_manual_fence f JOIN rx_event_fence e USING(scope,fence_id,version)
            WHERE f.scope=?""", (self.scope,)).fetchall()
        for peer, fence, version, event_id in rows:
            if self._inferred_fence(db, event_id) == (peer, fence, version):
                db.execute("""DELETE FROM rx_manual_fence
                    WHERE scope=? AND peer_id=? AND fence_id=? AND version=?""",
                    (self.scope, peer, fence, version))

    def event_control(self, event_id):
        control = super().event_control(event_id)
        saved = getattr(self, "_transport_event_control", None)
        if control and saved is not None:
            with self._db() as db:
                if self._inferred_fence(db, event_id):
                    # The transport returns its immutable first-publication metadata,
                    # or {} when this event has never entered its outbound journal.
                    return saved(event_id)
        return control

    def deferred_ready(self):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not getattr(self, "_external_fences_checked", False):
                self._retire_inferred_fences(db)
            ready = []
            for row in db.execute("SELECT * FROM rx_deferred WHERE scope=? AND state!='published' ORDER BY rowid", (self.scope,)):
                source = "event:"+row["event_id"]
                data = json.loads(row["data"])
                retained = (not self._replicas.blocked(db, source, self.clock())
                            and not self._replicas.media_missing(db, source, data))
                if row["state"] == "waiting":
                    # Previously unclassified facts can be published independently of old commands.
                    native = data.get("ext_msg_id") or data.get("source_message_id")
                    mapped = self._bound_command(db, native, row["peer_id"]) if retained else None
                    if mapped:
                        data["source_command_id"] = mapped
                    db.execute("UPDATE rx_deferred SET data=?,state='ready' WHERE scope=? AND event_id=?",
                               (canonical(data).decode() if mapped else row["data"], self.scope, row["event_id"]))
                if not retained:
                    continue
                # The frozen event keeps the raw hint for collision checks. The
                # published role follows the accepted receiver assignment.
                ready.append(self.outbound_fact(data))
        self._external_fences_checked = True
        return ready


class QidianCollectorBridge(CommandRecovery, CollectorBridge):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        read = self.native_reconcile
        self.ledger.action_conflict = lambda command: read(command).get("evidence") == "qidian-native-action-conflict"
        self.ledger._transport_event_control = self.adapters["oss"].store.event_control
