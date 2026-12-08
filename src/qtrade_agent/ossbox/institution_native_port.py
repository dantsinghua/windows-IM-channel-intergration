"""Institutional Qidian private chats keep the existing native wait budget.

Opening a chat still checks the profile card once. The pre-send step no longer
opens that card again. The signed wait, permission callback and receipt mapping
seen by the upstream caller stay the same.
"""
from __future__ import annotations
import copy
import re
import threading
import time

from relay.qtrade_native_port import QTradeNativePort
from relay.protocol import validate_command

from ..config import BusConfig
from ..bus import qidian_claim


class _ExpiredBeforeSubmit(Exception):
    pass


class InstitutionNativePort(QTradeNativePort):
    def __init__(self, *, clock=time.time, account_id=None, **kwargs):
        super().__init__(**kwargs)
        self.clock = clock
        self.account_id = account_id

    def _private(self, command):
        peer = command.get("peer_id") if isinstance(command, dict) else None
        return (self.channel == "qidian" and isinstance(peer, str)
                and re.fullmatch(r"[0-9]{5,20}", peer) and command.get("business_version") == "2.2")

    def native_reconcile(self, command):
        if not self._private(command):
            return super().native_reconcile(command)
        validate_command(command, self.binding)
        rows = self.store.qidian_claims(self.account_id, command["command_id"])
        originals = [row for row in rows if row["op"] == "send_text"
                     and row["origin_actor"] == qidian_claim.actor_for(command, row["account_id"], row["identity_epoch"])]
        if len(originals) != 1:
            return {"status": "unknown", "evidence": "qidian-original-command-unverified"}
        account_id, epoch, trace = (originals[0][key] for key in ("account_id","identity_epoch","trace_id"))
        if self.store.qidian_action_conflicted(trace):
            return {"status":"unknown", "evidence":"qidian-native-action-conflict"}
        key = self.store.idem_get(account_id, command["command_id"])
        if key and key["identity_epoch"] == epoch and (key["trace_id"] != trace or key["args_hash"] != self._args_hash(command)):
            return {"status": "unknown", "evidence": "qidian-original-key-conflict"}
        proof = self.store.qidian_action_proof(trace)
        if proof:
            return {"status": "sent", "native_id": proof["ext_msg_id"], "executed_at": proof["occurred_at"],
                    "evidence": "qidian-native-action:" + trace}
        result = self.store.get_command_result(trace) or {}
        data = result.get("data") or {}
        if (result.get("code") in ("SEND_FAILED", "RATE_LIMITED") and data.get("native_action_attempted") is False
                and isinstance(data.get("reason"), str) and data["reason"]):
            return {"status": "failed", "evidence": "qtrade-rejected-before-native:" + data["reason"][:160]}
        return {"status": "unknown", "evidence": "qidian-original-action-awaiting-proof"}

    def native_send(self, command):
        if not self._private(command):
            return super().native_send(command)

        # Only this call's wait and command factory change. The bound account,
        # permission callback and shared in-flight task registry remain identical.
        call = copy.copy(self)
        entered_wall, entered_monotonic = self.clock(), time.monotonic()
        merge_cutoff = threading.Event()
        signed_cutoff = threading.Event()
        native = None
        confirmation_budget = 0

        def within_merge_window(signed):
            if (native is None or getattr(native, "_qidian_deadline_closed", False)
                    or signed_cutoff.is_set() or merge_cutoff.is_set()):
                return False
            allowed = self.execution_permission(signed) is True
            elapsed = max(self.clock() - entered_wall, time.monotonic() - entered_monotonic)
            remaining = signed["expires_at"] - (entered_wall + elapsed)
            if min(remaining, 95.0-elapsed) <= 3 + confirmation_budget:
                signed_cutoff.set()
                return False
            if not allowed:
                return False
            window_ms = getattr(self.store, "out_merge_window_ms", None)
            # The native stamp is precise to a second. The final checked
            # device tap has a three-second transport timeout.
            start = getattr(native, "_qidian_started", None)
            merge_elapsed_ms = (max(self.clock()*1000 - start[0], (time.monotonic()-start[1])*1000)
                                if start else 0)
            if type(window_ms) is not int or merge_elapsed_ms >= window_ms - 4000:
                merge_cutoff.set()
                return False
            return True

        def private_command(account_id, signed):
            nonlocal native, confirmation_budget
            # The base port has validated the signed envelope before calling
            # this factory. Recalculate the budget *after* its account checks.
            elapsed = max(self.clock() - entered_wall, time.monotonic()-entered_monotonic)
            seconds = min(95.0-elapsed, signed["expires_at"]-entered_wall-elapsed)
            if seconds <= 0:
                raise _ExpiredBeforeSubmit
            call.timeout_seconds = seconds
            available_ms = max(1, int(seconds * 1000))
            get_confirm = getattr(getattr(self.bus, "cfg", None), "confirm_timeout_ms", None)
            confirm_ms = get_confirm("qidian") if callable(get_confirm) else BusConfig().confirm_timeout_qidian_ms
            confirmation_budget = confirm_ms/1000
            native = self.command_factory(account_id, signed)
            epoch = getattr(self.store, "native_identity", lambda _: {})(account_id).get("epoch", 0)
            qidian_claim.issue(native, qidian_claim.actor_for(signed, account_id, epoch))
            original_ms = native.timeout_ms
            if available_ms > confirm_ms:
                native.timeout_ms = min(80_000, available_ms - confirm_ms)
            else:
                # A short-lived command keeps at most its normal execution
                # allowance. The signed permission still governs the final tap.
                native.timeout_ms = min(native.timeout_ms, available_ms)
            if type(getattr(self.store, "out_merge_window_ms", None)) is not int:
                native.timeout_ms = min(native.timeout_ms, original_ms)
                call.timeout_seconds = min(call.timeout_seconds, self.timeout_seconds)
            if callable(self.execution_permission):
                call.execution_permission = within_merge_window
            return native

        call.command_factory = private_command
        def classify(result):
            data = getattr(result, "data", {}) or {}
            if getattr(result, "code", None) == "RATE_LIMITED" and data == {"native_action_attempted": False, "reason": "queue_full"}:
                return {"status": "failed", "evidence": "qtrade-rejected-before-native:queue_full"}
            outcome = QTradeNativePort._result(result)
            if data.get("native_action_attempted") is False and str(data.get("reason", "")).startswith("xunjia_native_permission_changed"):
                return {"status":"cancelled", "evidence":"qtrade-native-permission-changed-before-send"}
            return self.native_reconcile(command) if outcome["status"] == "sent" else outcome

        call._result = classify
        try:
            outcome = QTradeNativePort.native_send(call, command)
        except _ExpiredBeforeSubmit:
            return {"status": "failed", "evidence": "command-expired-before-execution"}
        finally:
            if native is not None:
                native._qidian_deadline_closed = True
        if (outcome.get("status") == "cancelled"
                and outcome.get("evidence") == "qtrade-native-permission-changed-before-send"):
            if signed_cutoff.is_set():
                return {"status": "failed", "evidence": "qtrade-native-signed-lifetime-insufficient-before-send"}
            if merge_cutoff.is_set():
                return {"status": "failed", "evidence": "qtrade-native-readback-window-expired-before-send"}
        return outcome
