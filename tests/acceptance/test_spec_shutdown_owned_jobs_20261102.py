"""A3 joint check: every admitted Store writer must quiesce before close."""
import asyncio
import threading

import pytest

from qtrade_agent.maintenance import CleanupReport
from tests.acceptance.test_spec_collector_lifecycle_20261102 import agent, isolated_environment


@pytest.mark.parametrize("owner", ["job", "account"])
async def test_shutdown_waits_for_admitted_job_and_account_writers(agent, owner):
    entered, release = asyncio.Event(), asyncio.Event()

    async def operation():
        entered.set()
        await release.wait()
        agent.store.settings_set("synthetic.admitted_writer", {"owner": owner})
        return {"complete": True}

    if owner == "job":
        job_id = agent.store.job_create(kind="diagnostics", actor="synthetic-test")
        task = agent.spawn_job(job_id, "diagnostics", operation)
    else:
        task = agent.accounts._spawn("synthetic-account", operation())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        result = await agent.stop(wait_s=0.05)
        assert result["phase"] == "DRAINING", f"Store closed while admitted {owner} still owned work"
        assert result["quiescent"] is False and not task.done()
        assert agent.store.con.execute("SELECT 1").fetchone()[0] == 1
        release.set()
        await asyncio.wait_for(task, 2)
        assert (await agent.stop(wait_s=2))["phase"] == "STOPPED"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await agent.stop(wait_s=2)


async def test_cancelled_job_keeps_its_running_thread_owned_until_store_write_finishes(agent, monkeypatch):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    failures = []

    def work():
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(5), "test thread release was not delivered"
            agent.store.settings_set("synthetic.cancelled_thread", {"finished": True})
            return CleanupReport(started_ms=agent.clock())
        except BaseException as exc:
            failures.append(type(exc).__name__)
            raise
        finally:
            finished.set()

    monkeypatch.setattr(agent.maintenance, "cleanup_once", work)
    job_id = agent.store.job_create(kind="system_cleanup", actor="synthetic-test")
    task = agent.spawn_job(job_id, "system_cleanup", agent.cleanup_job_body)
    cancel = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        cancel = asyncio.create_task(agent.cancel_job(job_id))
        await asyncio.wait({cancel}, timeout=0.05)
        result = await agent.stop(wait_s=0.05)
        assert result["phase"] == "DRAINING" and not result["quiescent"]
        assert not finished.is_set()
        assert agent.store.con.execute("SELECT 1").fetchone()[0] == 1
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)
        await asyncio.gather(task, cancel, return_exceptions=True)
        assert failures == []
        assert (await agent.stop(wait_s=2))["phase"] == "STOPPED"
    finally:
        release.set()
        await asyncio.to_thread(finished.wait, 2)
        await asyncio.gather(task, *([cancel] if cancel is not None else []), return_exceptions=True)
        await agent.stop(wait_s=2)
