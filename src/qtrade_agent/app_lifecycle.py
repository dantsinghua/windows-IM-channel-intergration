"""Own startup, configuration retries, admission and graceful shutdown."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

log = logging.getLogger("qtrade.app")

def _app_lock(app: Any, name: str) -> asyncio.Lock:
    lock = getattr(app, name, None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(app, name, lock)
    return lock

class AgentLifecycle:
    async def start(self, *, recover: bool = True) -> None:
        stop_task = self._stop_task
        if stop_task is not None and self._stop_phase != "STOPPED":
            raise RuntimeError("agent_stopping")
        async with _app_lock(self, "_lifecycle_lock"):
            if self._stop_task is not stop_task:
                raise RuntimeError("agent_stopping")
            if not self._started:
                self._stop_task = None
                self._stop_phase = "RUNNING"
                self._collector_stopping = False
                await self._configure_xunjia_v22()
                if self._collector_stopping:
                    raise RuntimeError("agent_stopping")
                await self.scheduler.start()
                self._started = True
                self._recovery_enabled = recover
                self._recovery_waiting = recover
                if recover:
                    self._schedule_recovery()

    def _schedule_recovery(self) -> None:
        if not (self._started and self._recovery_enabled and self._recovery_waiting):
            return
        if self._recovery_task is not None and not self._recovery_task.done():
            return
        async def run():
            try:
                if not await self.runtime.dockerd_ok():
                    return
                if not (self._started and self._recovery_enabled):
                    return
                await self.accounts.recover()
                self._recovery_waiting = False
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Dependency-ready account recovery failed; retry after readiness probe")
        self._recovery_task = asyncio.create_task(run(), name="recover")

    async def _collector_recovery_tick(self) -> None:
        # Scheduler owns cancellation and prevents overlapping attempts.
        due = self._collector_retry_at
        if self._started and due is not None and self.clock() / 1000 >= due:
            await self._configure_xunjia_v22()

    async def _configure_xunjia_v22(self) -> None:
        # Save, retry, and shutdown share this lock; a late factory cannot
        # replace the sole live host or escape shutdown's cleanup reference.
        from .app import AgentApp
        async with _app_lock(self, "_collector_lock"):
            if getattr(self, "_collector_stopping", False):
                return
            if getattr(self, "_collector_configured", False) and self.xunjia_v22_host is not None:
                return
            # Keep the applied revision and its public/secret configuration
            # consistent while a simultaneous save waits for initialization.
            async with _app_lock(self.collector_reporting_settings, "_lock"):
                await AgentApp._configure_collector_locked(self)

    async def _configure_collector_locked(self) -> None:
        from .ossbox.institution import InstitutionCollectorHost
        try:
            if self.xunjia_v22_host is not None and not isinstance(self.xunjia_v22_host,InstitutionCollectorHost):
                raise ValueError("legacy_host_requires_explicit_migration")
            if self.xunjia_v22_host is not None:
                # An unconfigured host is a failed attempt, never a reusable
                # configuration snapshot. Retain it until its cleanup succeeds.
                await self.xunjia_v22_host.stop()
                self.xunjia_v22_host = None
            if self.xunjia_v22_host is None:
                self.xunjia_v22_host=await InstitutionCollectorHost.from_settings(
                    self.collector_reporting_settings,store=self.store,bus=self.bus,loop=asyncio.get_running_loop(),
                    data_dir=self.data_dir,legacy_inbox_disabled=lambda:True,
                    friends_provider=self._xunjia_institution_friends,organization_provider=self._xunjia_v22_contacts,
                    history_provider=self._xunjia_institution_history_source,presence_provider=self._xunjia_institution_presence,
                    media_provider=self._xunjia_institution_media,
                    capture_refresher=self._capture_wechat_media_refresher,
                    clock=lambda:self.clock()/1000)
            if getattr(self, "_collector_stopping", False):
                return  # Keep the late factory result owned for shutdown only.
            await self.xunjia_v22_host.start()
            self._collector_configured = True
            self.oss_start_error=""
            self._collector_retry_at = None
            self._collector_retry_delay = 5.0
        except Exception as exc:
            self._collector_configured = False
            self.oss_start_error=getattr(exc,"reason","institution_collector_configuration_unavailable")
            self.collector_reporting_settings.state="error"
            retryable = isinstance(exc, (OSError, TimeoutError)) or self.oss_start_error == "vault_unavailable"
            if retryable:
                delay = getattr(self, "_collector_retry_delay", 5.0)
                self._collector_retry_at = self.clock() / 1000 + delay
                self._collector_retry_delay = min(delay * 2, 60.0)
            else:
                self._collector_retry_at = None
            log.error("Institution collector unavailable")

    async def stop(self, *, wait_s: float = 125.0) -> dict:
        """Budget only the caller's wait; the owned shutdown keeps dependencies."""
        task = self._stop_task
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            self.drained = True
            self._collector_stopping = True
            self._stop_phase = "STOP_REQUESTED"
            self._stop_pending = [{"owner": "app", "kind": "shutdown", "identity": "agent"}]
            self._stop_errors = []
            self._stop_started_at = time.monotonic()
            if getattr(self, "bus", None) is not None:
                self.bus.request_stop()
            task = self._stop_task = asyncio.create_task(self._stop_managed(), name="agent-stop")
            # Observe a late failure even when every caller has left its wait.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=wait_s)
        except asyncio.TimeoutError:
            if task.done():
                task.result()
        return {"phase": self._stop_phase, "quiescent": self._stop_phase in ("QUIESCENT", "CLOSING", "STOPPED"),
                "pending": [dict(item) for item in self._stop_pending],
                "errors": [dict(item) for item in self._stop_errors],
                "elapsed_s": time.monotonic() - self._stop_started_at}

    async def _stop_managed(self) -> None:
        async with _app_lock(self, "_lifecycle_lock"):
            try:
                await self._stop_locked()
            except Exception as exc:
                self._stop_errors = [{"owner": self._stop_pending[0]["owner"] if self._stop_pending else "app",
                                      "code": type(exc).__name__}]
                raise

    async def _retry_close(self, operation, *, owner, code):
        delay = 1
        while True:
            try:
                await operation()
            except RuntimeError as exc:
                if exc.args != (code,):
                    raise
                self._stop_errors = [{"owner": owner, "code": code}]
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
            else:
                self._stop_errors = []
                return

    async def _stop_locked(self) -> None:
        self._stop_phase = "DRAINING"
        self._collector_stopping = True
        self._recovery_enabled = False
        self._recovery_waiting = False
        self._collector_retry_at = None
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            await asyncio.gather(self._recovery_task, return_exceptions=True)
            self._recovery_task = None
        if self._started:
            self._stop_pending = [{"owner": "scheduler", "kind": "runner", "identity": "scheduler"}]
            await self.scheduler.stop()
            self._started = False
        while pending := [t for t in self.jobs.values() if not t.done()]:
            self._stop_pending = [{"owner": "jobs", "kind": "task", "identity": t.get_name()} for t in pending]
            await asyncio.gather(*(asyncio.shield(t) for t in pending), return_exceptions=True)
        self._stop_pending = [{"owner": "accounts", "kind": "task", "identity": "account-actions"}]
        await self.accounts.wait_quiescent()
        while self._blocking_tasks:
            self._stop_pending = [{"owner": "jobs", "kind": "thread", "identity": t.get_name()}
                                  for t in self._blocking_tasks]
            await asyncio.wait(tuple(self._blocking_tasks))
            # Let owners collect results and register the next I/O in their
            # already admitted sequence before rechecking the registry.
            await asyncio.sleep(0)
        async with _app_lock(self, "_collector_lock"):
            host = getattr(self, "xunjia_v22_host", None)
            self._collector_configured = False
            if host is not None:
                self._stop_pending = [{"owner": "collector", "kind": "shutdown",
                                       "identity": str(getattr(host, "workbench", "collector"))}]
                await self._retry_close(host.stop, owner="collector", code="OFFLINE_SNAPSHOT_NOT_UPLOADED")
            self.xunjia_v22_host = None
        await self._close_integrations()
