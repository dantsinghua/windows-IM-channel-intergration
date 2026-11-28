"""Durable, owner-bound cleanup tickets. Only negotiated pipe controls enter here."""
from __future__ import annotations
import asyncio
import hashlib
import json
import ntpath
from typing import Any

from .cleanup_worker import CleanupWorker
from .errors import WaError, FORBIDDEN, INVALID_ARGS, BUSY

CAPABILITY = "cleanup_ticket_v1"
METHODS = frozenset("wechat.cleanup." + action for action in ("register", "cancel", "handoff", "result"))
LEDGER = "wechat.cleanup.v1"
IDENTITY = ("pid", "created", "exe", "sid", "session_id")
RETRY_MS = (0, 1000, 5000, 15000, 30000, 60000)


def reject(reason: str) -> WaError:
    return WaError(FORBIDDEN, "Cleanup identity or authorization rejected", reason=reason)


def complete_identity(value: Any) -> bool:
    return (isinstance(value, dict) and type(value.get("pid")) is int and value["pid"] > 0
            and type(value.get("session_id")) is int and value["session_id"] > 0
            and all(isinstance(value.get(k), str) and value[k] and len(value[k]) <= 2048
                    for k in ("created", "exe", "sid")))


class CleanupManager(CleanupWorker):
    def __init__(self, db, native, hub, *, clock):
        self.db, self.native, self.hub, self.clock = db, native, hub, clock
        self._wake = asyncio.Event()
        self._worker = None
        self._closing = False

    def _load(self, con):
        row = con.execute("SELECT value_json FROM settings WHERE key=?", (LEDGER,)).fetchone()
        return json.loads(row[0]) if row else {"version": 1, "revision": 0, "tickets": {}}

    def _change(self, edit):
        # No await inside the transaction: the row revision and ticket revision
        # are read, compared and committed under the existing single-writer lock.
        with self.db.tx() as con:
            ledger = self._load(con)
            before = json.dumps(ledger, sort_keys=True)
            out = edit(ledger["tickets"])
            if json.dumps(ledger, sort_keys=True) != before:
                done = sorted((t for t in ledger["tickets"].values() if t["state"] == "DONE"),
                              key=lambda t: t.get("exit_observed_ms") or 0, reverse=True)
                for i, ticket in enumerate(done):
                    if i >= 64 or self.clock() - ticket["exit_observed_ms"] > 30 * 86400000:
                        del ledger["tickets"][ticket["ticket_id"]]
                ledger["revision"] += 1
                con.execute("INSERT INTO settings(key,value_json,updated_ms,updated_by) VALUES (?,?,?,?) "
                            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
                            "updated_ms=excluded.updated_ms, updated_by=excluded.updated_by",
                            (LEDGER, json.dumps(ledger), self.clock(), "svc:cleanup"))
        return out

    @staticmethod
    def receipt(ticket):
        return {k: ticket.get(k) for k in ("ticket_id", "revision", "state", "expires_ms", "attempts",
                "next_attempt_ms", "last_error", "exit_observed_ms")} | {
                    "cleanup_pending": ticket["state"] != "DONE"}

    def _owner(self, session):
        if self.hub.holder is not session or not session.holder:
            raise reject("cleanup_not_holder")
        owner = self.native.peer_identity(session.conn)
        if not complete_identity(owner) or owner["sid"] != self.hub._install_user_sid:
            raise reject("cleanup_peer_unverified")
        if session.cleanup_owner is not None and session.cleanup_owner != owner:
            raise reject("cleanup_peer_changed")
        session.cleanup_owner = dict(owner)
        return owner

    def _verify_target(self, target, owner, kind):
        if (not complete_identity(target) or target["sid"] != owner["sid"]
                or target["session_id"] != owner["session_id"]):
            raise reject("cleanup_target_unowned")
        if kind not in ("narrator", "chatlog-key", "chatlog-server"):
            raise reject("cleanup_kind_forbidden")
        basename = ntpath.basename(target["exe"]).lower()
        if basename != ("narrator.exe" if kind == "narrator" else "chatlog.exe"):
            raise reject("cleanup_executable_forbidden")
        if kind != "narrator" and not all(isinstance(target.get(k), str) and target[k]
                                          for k in ("resource_id", "work_dir", "sha256")):
            raise reject("cleanup_asset_unverified")
        if kind != "narrator" and target.get("mode") != kind.removeprefix("chatlog-"):
            raise reject("cleanup_resource_kind_mismatch")
        handle = self.native.open_process(target["pid"])
        try:
            if self.native.identity(handle) != target:
                raise reject("cleanup_target_changed")
        finally:
            self.native.close(handle)

    async def control(self, session, method, params):
        if method not in METHODS:
            raise reject("cleanup_method_forbidden")
        owner = await asyncio.to_thread(self._owner, session)
        if method.endswith(".register"):
            return await self._register(session, owner, params)
        ticket_id = params.get("ticket_id")
        if method.endswith(".result"):
            ticket = (self.db.get_setting(LEDGER) or {}).get("tickets", {}).get(ticket_id)
            self._authorize(ticket, owner)
            return self.receipt(ticket)
        if method.endswith(".cancel") and params.get("local_complete") is True:
            return await self._complete_local(owner, params)

        def authorize(tickets):
            ticket = tickets.get(ticket_id)
            self._authorize(ticket, owner)
            revision = params.get("revision")
            if type(revision) is not int or revision < 1 or revision > ticket["revision"]:
                raise reject("cleanup_revision_conflict")
            now = self.clock()
            if ticket["state"] == "RESERVED":
                raise reject("cleanup_acquisition_not_closed")
            if ticket["state"] == "ARMED":
                if revision != ticket["revision"]:
                    raise reject("cleanup_revision_conflict")
                ticket.update(state="PENDING", cancel_requested_ms=now, expires_ms=now + 120000,
                              next_attempt_ms=now, revision=ticket["revision"] + 1)
            elif (ticket["state"] == "PENDING" and now >= ticket["expires_ms"]):
                ticket.update(state="NEEDS_REVIEW", last_error="authorization_expired",
                              revision=ticket["revision"] + 1)
            return self.receipt(ticket)

        receipt = self._change(authorize)
        self._wake.set()  # Commit failure cannot reach this point.
        return receipt

    @staticmethod
    def _authorize(ticket, owner):
        if ticket is None or ticket["owner_process_identity"] != owner:
            raise reject("cleanup_ticket_unowned")

    async def _register(self, session, owner, params):
        attempt, account, kind = (params.get(k) for k in ("attempt_id", "account_id", "kind"))
        generation, target = params.get("generation"), params.get("target")
        scope = params.get("resource_scope")
        resource_only = scope == "selfheal" and account is None and kind == "chatlog-server"
        if scope is not None and not resource_only:
            raise reject("cleanup_resource_scope_invalid")
        if (params.get("protocol_version") != 1 or type(generation) is not int or generation < 1
                or not isinstance(attempt, str) or not 0 < len(attempt) <= 256
                or (not resource_only and (not isinstance(account, str) or not 0 < len(account) <= 64))):
            raise WaError(INVALID_ARGS, "Invalid cleanup registration", reason="cleanup_invalid_registration")
        if kind not in ("narrator", "chatlog-key", "chatlog-server"):
            raise reject("cleanup_kind_forbidden")
        phase = params.get("phase", "register")
        if phase not in ("register", "reserve", "bind"):
            raise reject("cleanup_registration_phase")
        key = {"attempt_id": attempt, "account_id": account, "kind": kind,
               "generation": generation, "target": target}
        if resource_only:
            key["resource_scope"] = scope
        reservation_id = params.get("reservation_id")
        if phase == "reserve":
            if target is not None or reservation_id is not None:
                raise reject("cleanup_reservation_has_target")
            ticket_id = "reserve-" + hashlib.sha256(json.dumps({**key, "owner": owner}, sort_keys=True).encode()).hexdigest()
        else:
            ticket_id = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        if params.get("ticket_id", ticket_id) != ticket_id:
            raise reject("cleanup_ticket_conflict")
        # Replayed registration can refer to an already-exited target. Its exact
        # content and original owner must match the durable record first.
        existing = (self.db.get_setting(LEDGER) or {}).get("tickets", {}).get(ticket_id)
        if existing:
            self._authorize(existing, owner)
            if phase == "bind" and existing.get("reservation_id") != reservation_id:
                raise reject("cleanup_reservation_conflict")
            return self.receipt(existing)
        if phase != "reserve":
            if phase == "bind":
                reservation = (self.db.get_setting(LEDGER) or {}).get("tickets", {}).get(reservation_id)
                self._check_reservation(reservation, owner, key, params.get("revision"))
            await asyncio.to_thread(self._verify_target, target, owner, kind)
        if self.hub.holder is not session:
            raise reject("cleanup_holder_changed")

        def register(tickets):
            if ticket_id in tickets:
                self._authorize(tickets[ticket_id], owner)
                if phase == "bind" and tickets[ticket_id].get("reservation_id") != reservation_id:
                    raise reject("cleanup_reservation_conflict")
                return self.receipt(tickets[ticket_id])
            if phase == "reserve":
                for old in tickets.values():
                    if old.get("reservation_id") == ticket_id:
                        self._authorize(old, owner)
                        return self.receipt(old)
            if phase == "bind":
                self._check_reservation(tickets.get(reservation_id), owner, key, params.get("revision"))
            elif sum(t["state"] != "DONE" for t in tickets.values()) >= 64:
                raise WaError(BUSY, "Cleanup ticket capacity exhausted", reason="cleanup_capacity")
            for old in tickets.values():
                if phase == "bind" and old["ticket_id"] == reservation_id:
                    continue
                if (old["attempt_id"], old["kind"], old["generation"]) == (attempt, kind, generation):
                    raise reject("cleanup_generation_conflict")
                if target is not None and old["state"] != "DONE" and old["target"] == target:
                    raise reject("cleanup_resource_already_owned")
            ticket = {**key, "ticket_id": ticket_id, "protocol_version": 1,
                      "owner_process_identity": dict(owner), "holder_generation": session.cleanup_generation,
                      "install_sid": owner["sid"], "accepted_ms": self.clock(), "revision": 1,
                      "state": "RESERVED" if phase == "reserve" else "ARMED",
                      "cancel_requested_ms": None, "expires_ms": None,
                      "attempts": 0, "next_attempt_ms": None, "last_error": None,
                      "exit_observed_ms": None, "receipt_revision": 1}
            if phase == "bind":
                reserved = tickets.pop(reservation_id)
                ticket.update(reservation_id=reservation_id, accepted_ms=reserved["accepted_ms"])
            tickets[ticket_id] = ticket
            return self.receipt(ticket)
        return self._change(register)

    def _check_reservation(self, reserved, owner, key, revision):
        self._authorize(reserved, owner)
        if (reserved["state"] != "RESERVED" or type(revision) is not int or reserved["revision"] != revision
                or reserved.get("resource_scope") != key.get("resource_scope")
                or any(reserved[k] != key[k] for k in ("attempt_id", "account_id", "kind", "generation"))):
            raise reject("cleanup_reservation_conflict")

    def _exit_observed(self, target):
        try:
            handle = self.native.open_process(target["pid"])
        except ProcessLookupError:
            return True
        try:
            # Exit is a kernel-handle fact; terminal process metadata may be gone.
            return self.native.wait_exit(handle, 0)
        finally:
            self.native.close(handle)

    async def _complete_local(self, owner, params):
        ticket_id = params.get("ticket_id")
        ticket = (self.db.get_setting(LEDGER) or {}).get("tickets", {}).get(ticket_id)
        self._authorize(ticket, owner)
        if ticket["state"] == "DONE":
            return self.receipt(ticket)
        if type(params.get("revision")) is not int or params["revision"] != ticket["revision"]:
            raise reject("cleanup_revision_conflict")
        if ticket["state"] == "RESERVED":
            if params.get("acquire_closed") is not True:
                raise reject("cleanup_acquisition_not_closed")
        elif ticket["state"] == "ARMED":
            try:
                if not await asyncio.to_thread(self._exit_observed, ticket["target"]):
                    return self.receipt(ticket)
            except Exception:
                return self.receipt(ticket)  # Unknown is not successful exit.
        else:
            return self.receipt(ticket)  # The worker owns an authorized cleanup.

        def complete(tickets):
            current = tickets.get(ticket_id)
            self._authorize(current, owner)
            if current["revision"] != ticket["revision"]:
                raise reject("cleanup_revision_conflict")
            current.update(state="DONE", exit_observed_ms=self.clock(), revision=current["revision"] + 1,
                           last_error=None, receipt_revision=current["revision"] + 1)
            return self.receipt(current)
        return self._change(complete)

    def _execute(self, ticket):
        target, owner = ticket["target"], ticket["owner_process_identity"]
        try:
            handle = self.native.open_process(target["pid"])
        except ProcessLookupError:
            return True, None
        try:
            try:
                current = self.native.identity(handle)
            except Exception:
                if self.native.wait_exit(handle, 0):
                    return True, None
                raise
            if self.native.wait_exit(handle, 0):
                return True, None
            if current != target or current["sid"] != owner["sid"] or current["session_id"] != owner["session_id"]:
                return False, "identity_conflict"
            self.native.terminate(handle)
            done = self.native.wait_exit(handle, 1.5)
            return done, None if done else "exit_not_observed"
        finally:
            self.native.close(handle)
