"""Authenticated diagnostics for the existing, single-slot scheduled Qidian read."""
import asyncio
import logging
import sqlite3
from threading import Lock

from qtrade_agent.adapters.qidian.maindb import MainDbError
from qtrade_agent.adapters.qidian.poll import FULL_POLL_FAILURES, full_poll_observer

log = logging.getLogger("qtrade.station.full_poll")
EMPTY = dict(state="unobserved", skip_reason=None, round_started_ms=None, last_read_attempt_ms=None,
             last_read_success_ms=None, last_failure_ms=None, last_failure_reason=None, last_failure_os_error=None)


class StationFullPoll:
    def __init__(self, agent):
        self.agent = agent
        self.lock = Lock()
        self.scope = self.ticket = self.last_transition = None
        self.data = EMPTY.copy()

    def _account(self):
        store = self.agent.store
        try:
            row = store.get_account("qd01") or {}
            identity = store.native_identity("qd01")
            match = (row.get("channel") == "qidian" and row.get("self_uid") == self.agent.station_uid
                     and identity.get("uid", self.agent.station_uid) == self.agent.station_uid)
            return (identity.get("epoch", 0), match), bool(match and row.get("enabled") and row.get("state") in ("running", "degraded"))
        except sqlite3.Error:
            # An unavailable diagnostic snapshot must not change whether the actual job runs.
            return None, None

    def _record(self, ticket, state, reason=None, os_error=None):
        with self.lock:
            if self.ticket is not ticket:
                return
            if state == "exception":
                # A selection or adapter failure before reader entry is a scheduler error,
                # not evidence that the source was read.
                state = "failed" if self.data["state"]=="reading" else "interrupted"
                reason = "reader_error" if state=="failed" else None
            now = self.agent.clock()
            self.data.update(state=state, skip_reason=reason if state=="skipped" else None)
            if state == "reading":
                self.data["last_read_attempt_ms"] = now
                return
            if state == "ok":
                self.data["last_read_success_ms"] = now
            elif state == "failed":
                reason = reason if reason in FULL_POLL_FAILURES else "reader_error"
                os_error = os_error if reason=="open_failed" and os_error in MainDbError.OS_ERRORS else None
                self.data.update(last_failure_ms=now, last_failure_reason=reason, last_failure_os_error=os_error)
            self.ticket = None
            transition = (state, reason, os_error)
            if transition != self.last_transition:
                self.last_transition = transition
                log.info("qidian_full_poll slot=qd01 state=%s reason=%s os_error=%s", *transition)

    async def run(self):
        agent = self.agent
        scope, eligible = self._account()
        ticket = object()
        with self.lock:
            if self.scope != scope:
                self.data = EMPTY.copy()
                self.last_transition = None
            self.scope, self.ticket = scope, ticket
            self.data.update(state="scheduled", skip_reason=None, round_started_ms=agent.clock())

        def observe(acct, state, reason=None, os_error=None):
            if acct.id=="qd01" and acct.self_uid==agent.station_uid:
                self._record(ticket, state, reason, os_error)

        handle = full_poll_observer.set(observe)
        try:
            accounts, reason = agent._select_qidian_accounts()
            if not accounts:
                if reason=="online_unverified":
                    if eligible is False: reason="account_not_eligible"
                    elif agent.clock()/1000 >= agent.proof_until: reason="native_offline"
                    else: reason="host_not_online"
                self._record(ticket, "skipped", reason)
            else:
                for account in accounts:
                    await agent.adapters["qidian"].poll(account)
        except asyncio.CancelledError:
            self._record(ticket, "interrupted")
            raise
        except Exception:
            self._record(ticket, "exception")
            raise RuntimeError("qidian_full_poll_failed") from None
        finally:
            full_poll_observer.reset(handle)
            # Invalidate late thread completions, including a cancelled to_thread.
            self._record(ticket, "interrupted")

    def status(self):
        agent = self.agent
        scope, _ = self._account()
        bootstrap_ms = None
        if scope is not None and scope[1]:
            try:
                cursor = agent.store.cursor_get("qd01", "qidian_bootstrap")
                confirmed_scope, _ = self._account()
                if (confirmed_scope==scope and cursor and cursor.value==agent.station_uid
                        and type(cursor.value_int) is int and type(cursor.updated_ms) is int):
                    bootstrap_ms = cursor.updated_ms
                scope = confirmed_scope
            except sqlite3.Error:
                scope = None
        with self.lock:
            data = dict(self.data if scope is not None and scope==self.scope else EMPTY)
        return dict(data, slot="qd01", registered="qidian_poll_all" in agent.scheduler.jobs, bootstrap_ms=bootstrap_ms)
