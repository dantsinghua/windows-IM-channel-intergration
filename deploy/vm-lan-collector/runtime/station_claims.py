"""Replay a still-current, previously signed claim decision on its original reply route."""
from contextvars import ContextVar
from threading import RLock

from qtrade_agent.ossbox.claim_wire import claim_reply_path
from relay.gateway_paths import CONTRACT
from relay.protocol import Codec, ProtocolError, digest
from server.receiver_ledger import ContextShapeError


class ClaimReplay:
    def __init__(self, institution):
        self.site = institution
        publisher = self.site.publisher
        self.handle_original = self.site._sync_request
        self.client_original = publisher.client
        self.active_request = ContextVar("station_claim_input", default=None)
        self.control_lock = RLock()
        with publisher.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS station_claim_reply(
                channel TEXT NOT NULL, uid TEXT NOT NULL, request_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL, original_message TEXT NOT NULL, complete INTEGER NOT NULL,
                expires_at REAL NOT NULL, filename TEXT NOT NULL, wire BLOB,
                PRIMARY KEY(channel,uid,request_id))""")
            db.execute("UPDATE station_claim_reply SET wire=NULL WHERE wire IS NOT NULL AND expires_at<=?", (self.site.clock(),))
        publisher.client = self.publishing_client
        self.site._sync_request = self.handle
        make_host = self.site._make_host
        def make_guarded_host(row):
            account = make_host(row)
            if row["channel"] == "qidian":
                self.protect_activation((row["id"], str(row["self_uid"])), account)
            return account
        self.site._make_host = make_guarded_host
        for pair, host in tuple(self.site.hosts.items()):
            if host.ledger.binding.channel == "qidian":
                self.protect_activation(pair, host)

    def _owner(self, lease, pair, host):
        if not self.site._running(lease) or self.site.hosts.get(pair) is not host or not host._active:
            raise ProtocolError("CONTEXT_ACCOUNT_NOT_READY")

    def _route(self, channel, uid, p):
        return claim_reply_path(self.site.keys.institution_id, self.site.workbench, channel, uid, p["consumer_id"])

    def _codec(self, channel, uid):
        return Codec(self.site.keys.binding(self.site.workbench, uid, channel=channel), clock=self.site.clock)

    def _current(self, host, channel, uid, result):
        registry = self.site.publisher.claims
        row = registry.rows().get((channel, uid))
        return (row is not None and all(row[k] == result[k] for k in (
            "consumer_id", "holder_id", "generation", "context_id", "context_version"))
            and registry.current_context(host.ledger) == (result["context_id"], result["context_version"]))

    @staticmethod
    def _matches(result, p):
        return (result.get("contract") == CONTRACT and result.get("op") == "account_claim_result"
                and result.get("status") == "granted"
                and all(result.get(k) == p[k] for k in (
                    "request_id", "consumer_id", "holder_id", "context_id", "renewal_challenge"))
                and type(result.get("context_version")) is int and result["context_version"] >= p["context_version"]
                and type(result.get("generation")) is int and result["generation"] in (
                    p["expected_generation"], p["expected_generation"] + 1))

    def _record(self, pending, filename, wire):
        scope, fp, input_id, p, host = pending
        channel, uid, req = scope
        envelope = self._codec(channel, uid).unpack(wire)
        result = envelope["payload"]
        if (envelope["kind"] != "manifest" or result.get("contract") != CONTRACT or result.get("op") != "account_claim_result"):
            return filename, wire
        if result.get("status") != "granted":
            with self.site.publisher.db() as db:
                prior = db.execute("SELECT 1 FROM station_claim_reply WHERE channel=? AND uid=? AND request_id=? AND fingerprint=?",
                                   (*scope, fp)).fetchone()
            if prior:
                # Presence may have expired after we admitted an interrupted
                # original for recovery. Never overwrite its recorded grant.
                raise ProtocolError("CONTEXT_ACCOUNT_NOT_READY")
            return filename, wire
        if not self._matches(result, p) or not self._current(host, channel, uid, result):
            raise ProtocolError("STATION_CLAIM_DECISION_SCOPE_CHANGED")
        with self.site.publisher.db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT fingerprint,filename,wire FROM station_claim_reply WHERE channel=? AND uid=? AND request_id=?", scope).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fp:
                    raise ContextShapeError("ACCOUNT_CLAIM_REQUEST_ID_REUSED")
                if not existing["wire"]:
                    raise ContextShapeError("ACCOUNT_CLAIM_DECISION_RETIRED")
                return existing["filename"], bytes(existing["wire"])
            # A new legitimate challenge supersedes the previous decision's
            # replay bytes. The request tombstone still prevents ID reuse.
            db.execute("UPDATE station_claim_reply SET wire=NULL WHERE channel=? AND uid=? AND wire IS NOT NULL", (channel, uid))
            db.execute("INSERT INTO station_claim_reply VALUES(?,?,?,?,?,0,?,?,?)",
                       (*scope, fp, input_id, envelope["expires_at"], filename, wire))
        return filename, wire

    def publishing_client(self, path):
        client = self.client_original(path)
        pending = self.active_request.get()
        if pending is None:
            return client
        (channel, uid, _), _, _, p, _ = pending
        if path != self._route(channel, uid, p):
            return client
        journal = self
        class Capture:
            def upload(self, filename, wire):
                # SnapshotPublisher has already signed the bytes. Persist them
                # before network I/O so an ambiguous upload can be recovered.
                original_name, original_wire = journal._record(pending, filename, wire)
                return client.upload(original_name, original_wire)
        return Capture()

    def protect_activation(self, pair, host):
        adapter = host.bridge.adapters["oss"]
        if getattr(adapter, "_station_ready_guard", False):
            return
        publish = adapter.publish_manifest
        def publish_checked(payload, **options):
            if payload.get("op") == "context_ready" and not self.site.online(*pair):
                raise ProtocolError("CONTEXT_ACCOUNT_NOT_READY")
            return publish(payload, **options)
        # Leave valid offline activations in the SDK ledger, with no ACK.
        # Select other controls in the SDK's original order so an earlier
        # activation cannot hide a later release or an exact XC reply replay.
        offline = ContextVar("station_deferred_activations", default=None)
        pending = adapter.store.pending
        def selectable(stream, *, limit=None, prioritize_control=False):
            deferred = offline.get()
            if deferred is None or stream != adapter.stream:
                return pending(stream, limit=limit, prioritize_control=prioritize_control)
            rows = pending(stream, prioritize_control=prioritize_control)
            now = self.site.clock()
            rows = [r for r in rows if r["kind"] != "manifest" or r["envelope"]["expires_at"] <= now or (
                r["envelope"]["payload"].get("op") != "activate_context" and r["envelope"]["message_id"] not in deferred)]
            return rows if limit is None else rows[:limit]
        poll = adapter._poll_pending
        def poll_pending(limit, control_intake):
            if self.site.online(*pair):
                return poll(limit, control_intake)
            with self.site.publisher.db() as db:
                held = {r[0] for r in db.execute(
                    "SELECT original_message FROM station_claim_reply WHERE channel=? AND uid=? AND complete=0 AND wire IS NOT NULL",
                    (host.ledger.binding.channel, pair[1]))}
            reset = offline.set(held)
            try:
                return poll(limit, control_intake)
            finally:
                offline.reset(reset)
        adapter.publish_manifest, adapter.store.pending, adapter._poll_pending = publish_checked, selectable, poll_pending
        adapter._station_ready_guard = True

    def handle(self, lease, pair, host, data):
        p = data["payload"]
        channel = host.ledger.binding.channel
        if (channel != "qidian" or p.get("contract") != CONTRACT
                or p.get("op") not in ("claim_account", "release_account", "activate_context")):
            return self.handle_original(lease, pair, host, data)
        with self.control_lock:
            self._owner(lease, pair, host)
            self.protect_activation(pair, host)
            if p["op"] == "release_account":
                result = self.handle_original(lease, pair, host, data)
                row = self.site.publisher.claims.rows().get((channel, pair[1]))
                if row is not None and row["consumer_id"] is None:
                    with self.site.publisher.db() as db:
                        db.execute("UPDATE station_claim_reply SET wire=NULL WHERE channel=? AND uid=? AND wire IS NOT NULL",
                                   (channel, pair[1]))
                return result
            if p["op"] == "activate_context":
                if not self.site.online(*pair):
                    raise ProtocolError("CONTEXT_ACCOUNT_NOT_READY")
                return self.handle_original(lease, pair, host, data)
            self.site.publisher.claims.validate(p, self.site.clock())
            uid = pair[1]
            scope = (channel, uid, p["request_id"])
            fp = digest([self.site.keys.institution_id, self.site.workbench, *scope, p])
            with self.site.publisher.db() as db:
                row = db.execute("SELECT * FROM station_claim_reply WHERE channel=? AND uid=? AND request_id=?", scope).fetchone()
            if row is not None:
                if row["fingerprint"] != fp:
                    raise ContextShapeError("ACCOUNT_CLAIM_REQUEST_ID_REUSED")
                if row["wire"] is None or row["expires_at"] <= self.site.clock():
                    raise ContextShapeError("ACCOUNT_CLAIM_DECISION_RETIRED")
                wire = bytes(row["wire"])
                try:
                    envelope = self._codec(channel, uid).unpack(wire)
                except ProtocolError:
                    raise ContextShapeError("ACCOUNT_CLAIM_ORIGINAL_REPLY_INVALID") from None
                old = envelope["payload"]
                if envelope["kind"] != "manifest" or not self._matches(old, p) or not self._current(host, channel, uid, old):
                    raise ContextShapeError("ACCOUNT_CLAIM_DECISION_RETIRED")
                # A previously interrupted original delivery still owes its
                # online-only activation/ready path. Never ACK that original
                # as complete solely because its grant is already durable.
                resume = not row["complete"] and row["original_message"] == data["message_id"]
                if resume and not self.site.online(*pair):
                    raise ProtocolError("CONTEXT_ACCOUNT_NOT_READY")
                if not resume:
                    self._owner(lease, pair, host)
                    self.client_original(self._route(channel, uid, p)).upload(row["filename"], wire)
                    return
            token = self.active_request.set((scope, fp, data["message_id"], p, host))
            try:
                self.handle_original(lease, pair, host, data)
            finally:
                self.active_request.reset(token)
            with self.site.publisher.db() as db:
                db.execute("UPDATE station_claim_reply SET complete=1 WHERE channel=? AND uid=? AND request_id=? AND fingerprint=?",
                           (*scope, fp))


def install_claim_replay(host):
    if host is not None and not hasattr(host, "_vm_claim_replay"):
        host._vm_claim_replay = ClaimReplay(host)
