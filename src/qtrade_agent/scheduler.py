"""scheduler 模块(02 §2.2.11)—— 周期任务:每任务一个 task;同名任务不重入(上一轮没跑完就跳过本轮并计数);``trigger(name)`` 立即触发一轮。

本期注册的任务由 app.py 装配:企点全量轮 ``qidian_poll_all``(每 ``[adapters.qidian] poll_interval_s``)、群缺口 ``qidian_gaps_all``(每 ``gap_check_interval_s``)。
邮件/备份/保留期清理/资源自校准等任务在各自模块落地时再注册。
"""
from __future__ import annotations
import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional
from .events import TZ_SHANGHAI
from .config import H13_INTERVAL_S
from .adapters.qq import H08_INTERVAL_S
from .healthloop import H05_STEADY_INTERVAL_S
from .maintenance import DiskFullError

log = logging.getLogger("qtrade.scheduler")

TaskFn = Callable[[], Awaitable[None]]


@dataclass
class Job:
    name: str
    interval_s: float
    fn: TaskFn
    run_immediately: bool = False
    timeout_s: float = 300.0
    runs: int = 0
    skipped: int = 0            # 上一轮没跑完就到点 ⇒ 跳过并计数(02 §2.2.11:同名任务不重入)
    errors: int = 0
    last_started_ms: Optional[int] = None
    last_finished_ms: Optional[int] = None
    last_error: Optional[str] = None
    _running: bool = field(default=False, repr=False)
    _task: Optional[asyncio.Task] = field(default=None, repr=False)      # 计时循环
    _runner: Optional[asyncio.Task] = field(default=None, repr=False)    # 正在执行的那一轮
    _kick: Optional[asyncio.Event] = field(default=None, repr=False)


class Scheduler:
    def __init__(self, *, clock: Callable[[], int] = lambda: int(time.time() * 1000)):
        self.jobs: dict[str, Job] = {}
        self._clock = clock
        self._started = False

    def register(self, name: str, interval_s: float, fn: TaskFn, *, run_immediately: bool = False, timeout_s: float = 300.0) -> Job:
        if name in self.jobs:
            raise ValueError(f"scheduler job already registered: {name}")
        job = Job(name=name, interval_s=interval_s, fn=fn, run_immediately=run_immediately, timeout_s=timeout_s)
        self.jobs[name] = job
        if self._started:
            self._spawn(job)
        return job

    async def start(self) -> None:
        self._started = True
        for job in self.jobs.values():
            self._spawn(job)

    async def stop(self) -> None:
        self._started = False
        tasks = [t for j in self.jobs.values() for t in (j._task, j._runner) if t is not None]
        for j in self.jobs.values():
            if j._task is not None:
                j._task.cancel()
        # Stop timers, but let admitted rounds finish with their dependencies
        # alive. Cancelling a runner may leave its synchronous I/O running.
        for t in tasks:
            try:
                await asyncio.shield(t)
            except asyncio.CancelledError:
                if not t.cancelled():
                    raise
            except Exception:
                pass
        for j in self.jobs.values():
            j._task = j._runner = None
            j._running = False

    def trigger(self, name: str) -> None:
        """立即触发一轮(不等间隔);任务正在跑时同样记一次 skipped,不排队重跑。"""
        job = self.jobs[name]
        if job._kick is not None:
            job._kick.set()

    async def run_once(self, name: str) -> bool:
        """同步地跑一轮(测试与 API 手动触发用);正在跑则跳过并返回 False。"""
        return await self._run(self.jobs[name])

    def _spawn(self, job: Job) -> None:
        job._kick = asyncio.Event()
        job._task = asyncio.create_task(self._loop(job), name=f"sched:{job.name}")

    async def _run(self, job: Job) -> bool:
        if job._running:
            job.skipped += 1
            log.warning("scheduler 任务 %s 上一轮未完成,跳过本轮(skipped=%d)", job.name, job.skipped)
            return False
        job._running = True
        job.last_started_ms = self._clock()
        try:
            await asyncio.wait_for(job.fn(), timeout=job.timeout_s)
            job.runs += 1
        except asyncio.TimeoutError:
            # 一轮卡死就不能占着名字不放。否则后面每一轮都跳过，重启和画面都排在它后面。
            job.errors += 1
            job.last_error = "timeout"
            log.warning("scheduler 任务 %s 超过 %.0fs，本轮作废", job.name, job.timeout_s)
        except Exception as e:                      # 单轮异常不杀任务
            job.errors += 1
            job.last_error = repr(e)
            log.exception("scheduler 任务 %s 本轮异常: %s", job.name, e)
        finally:
            job.last_finished_ms = self._clock()
            job._running = False
        return True

    def _launch(self, job: Job) -> None:
        """到点 / 被 trigger:启动一轮;上一轮还在跑就跳过并计数(计时循环不等执行,否则「跳过」永远观察不到)。"""
        if job._running:
            job.skipped += 1
            log.warning("scheduler 任务 %s 上一轮未完成,跳过本轮(skipped=%d)", job.name, job.skipped)
            return
        job._runner = asyncio.create_task(self._run(job), name=f"sched-run:{job.name}")

    async def _loop(self, job: Job) -> None:
        assert job._kick is not None
        if job.run_immediately:
            self._launch(job)
        while True:
            try:
                await asyncio.wait_for(job._kick.wait(), timeout=job.interval_s)
            except asyncio.TimeoutError:
                pass
            job._kick.clear()
            self._launch(job)

    def snapshot(self) -> dict[str, dict]:
        return {n: {"interval_s": j.interval_s, "runs": j.runs, "skipped": j.skipped, "errors": j.errors,
                    "last_started_ms": j.last_started_ms, "last_finished_ms": j.last_finished_ms, "last_error": j.last_error}
                for n, j in self.jobs.items()}


app_log = logging.getLogger("qtrade.app")

H02_INTERVAL_S = 30         # 04 H02:每 30 s ping(离线后按 [winagent] probe_interval_s 重探)
H03_INTERVAL_S = 30         # 04 H03:dockerd 每 30 s
WEBHOOK_TICK_S = 0.5        # 02 §2.2.7 字面:投递器每 500 ms 一轮
DISK_TICK_S = 15            # §2.8.8 磁盘水位与 health 同 15 s 一轮
CALIB_TICK_S = 300          # 04 §2.5.3:漂移检查 + 零账号自动重测
MAIL_SEND_TICK_S = 5        # 06 §2.4:出站队列消费单线程
MAIL_CONFIRM_TICK_S = 60    # 02 §2.2.11 同 60 s 节拍
MAIL_SECRET_MIGRATE_S = 300  # S-8 存量明文迁移的重试节拍(无明文时只读不写);规格未定,取 5 min
DAILY_TICK_S = 60           # daily_at 包装的检查节拍(每分钟看一次到点没有)


def daily_at(hhmm: str, fn: Callable[[], Awaitable[Any]], *, store, key: str, clock) -> Callable[[], Awaitable[None]]:
    """把「每日 HH:MM 一次」包成 scheduler 认识的「固定间隔」任务(scheduler 只有间隔、没有日历触发)。

    每 ``DAILY_TICK_S`` 一轮:到点(本地 Asia/Shanghai,00 §6)且**今天还没跑过**才跑;跑过的日期落
    ``settings[key]``,重启后不会重复跑。🔴 首轮遇到「今天已过点但库里没记录」只补记日期**不补跑**——
    否则装完 Agent 的那一刻就会立刻跑一次清理/备份,不是 §2.8.4「03:00 定时」的意思。
    """
    async def tick() -> None:
        now = datetime.fromtimestamp(clock() / 1000, tz=TZ_SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        if now.strftime("%H:%M") < hhmm:
            return
        if (last := store.settings_get(key)) == today:
            return
        store.settings_set(key, today, actor="system:scheduler")
        if last is None:
            app_log.info("daily_at(%s) 首轮只登记日期、不补跑(key=%s)", hhmm, key)
            return
        await fn()
    return tick


def register_application_tasks(self):
    self.scheduler.register("qidian_poll_all", self.cfg.qidian.poll_interval_s, self.qidian_poll_all)
    self.scheduler.register("qidian_login_probe", 5, self.accounts.probe_manual_logins)
    self.scheduler.register("qq_login_probe", 1, self.accounts.poll_qq_logins)
    self.scheduler.register("qq_webui_expiry", 1, self.accounts.expire_qq_webui)
    self.scheduler.register("qidian_gaps_all", self.cfg.qidian.gap_check_interval_s, self.qidian_gaps_all)
    self.scheduler.register("outbox_ws_retention", 3600, self.outbox_retention)
    self.scheduler.register("winagent_probe", min(H02_INTERVAL_S, self.cfg.winagent.probe_interval_s), self.winagent_probe, run_immediately=True)
    self.scheduler.register("dockerd_probe", H03_INTERVAL_S, self.dockerd_probe, run_immediately=True)
    self.scheduler.register("h13_clock_sync", H13_INTERVAL_S, self.h13_probe, run_immediately=True)
    self.scheduler.register("health_containers", self.cfg.health.container_check_s, self.healthloop.check_containers)      # H04
    self.scheduler.register("health_adb", self.cfg.health.adb_check_s, self.healthloop.check_adb)                          # H06
    self.scheduler.register("health_boot", H05_STEADY_INTERVAL_S, self.healthloop.check_boot)                              # H05 稳态
    self.scheduler.register("login_remind", 60, self.accounts.login_remind)                                                # 05 §2.5.4
    self.scheduler.register("health_napcat", H08_INTERVAL_S, self.qqhealth.check)                                          # 04 H08,每 15 s
    self.scheduler.register("health_wechat", self.cfg.wechat_adapter.poll_interval_s, self.healthloop.check_wechat)        # 05 §2.5.4 两条
    self.scheduler.register("wechat_slot_reaper", self.cfg.wechat.slot_reaper_interval_s, self.wechat_slot.reap)           # 02 §2.2.5 ②
    self.scheduler.register("wechat_cancel_retry", 5, self.accounts.retry_wechat_cancellations)
    self.scheduler.register("wechat_poll_all", 1, self.wechat_poll_all)                                                    # 节拍由 poller 自报
    self.scheduler.register("webhook_dispatch", WEBHOOK_TICK_S, self.webhooks.tick)                                        # 02 §2.2.7
    self.scheduler.register("disk_watermark", DISK_TICK_S, self.disk_tick)                                                 # §2.8.8
    self.scheduler.register("pool_calibrate_drift", CALIB_TICK_S, self.calib_tick)                                         # 04 §2.5.3
    self.scheduler.register("retention_cleanup", DAILY_TICK_S,
                            daily_at(self.cfg.retention.cleanup_at, self.cleanup_job, store=self.store,
                                     key="scheduler.last_retention_cleanup_date", clock=self.clock))                       # §2.8.4 03:00
    self.scheduler.register("db_backup", DAILY_TICK_S,
                            daily_at(self.cfg.backup.backup_at, self.backup_job, store=self.store,
                                     key="scheduler.last_db_backup_date", clock=self.clock))                               # §3.3 03:30
    self.scheduler.register("mail_inbound", self.cfg.mail.inbound.poll_interval_s, self.mail_inbound_tick)                 # 06 §2.1
    self.scheduler.register("mail_outbound", MAIL_SEND_TICK_S, self.mail_outbound_tick)                                    # 06 §2.4
    self.scheduler.register("mail_confirm_reaper", MAIL_CONFIRM_TICK_S, self.mail_confirm_tick)                            # 06 §2.3.6
    # S-8(backend-sec-1):存量 `mail_routes` 明文凭据迁入 Vault;要连 Vault ⇒ 放运行期(不在 `--init-db`),Vault 不在就下轮再试
    self.scheduler.register("mail_route_secret_migrate", MAIL_SECRET_MIGRATE_S, self.mail_secret_migrate_tick, run_immediately=True)
    # backend-sec-2:#89 存量 `settings['config.<group>'|'config.__all__']` 里嵌套的明文密钥迁入 Vault;同上放运行期
    self.scheduler.register("settings_secret_migrate", MAIL_SECRET_MIGRATE_S, self.settings_secret_migrate_tick, run_immediately=True)
    self.scheduler.register("monitor_sample", self.cfg.monitor.sample_interval_s, self.monitor_tick)                       # 04 §2.4.5
    self.scheduler.register("jobs_reclaimer", self.cfg.jobs.reclaim_interval_s, self.reclaimer.reclaim_once)               # 02 §3.1 R6-16
    self.scheduler.register("public_endpoint_probe", 60, self.endpoint_probe.tick)                                         # E-3;默认关
    self.scheduler.register("media_fetch", 5, self.media_tick)                                                             # 02 §2.8.2


class ApplicationJobs:
    async def run_blocking(self, fn, /, *args, **kwargs):
        """Own one synchronous I/O call until it exits, even if its waiter cancels."""
        task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs),
                                   name=f"blocking:{getattr(fn, '__name__', 'call')}")
        self._blocking_tasks.add(task)
        cancelled = False
        try:
            while True:
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                    if task.done():
                        return task.result()
        finally:
            self._blocking_tasks.discard(task)
            if cancelled:
                if task.done() and not task.cancelled() and task.exception() is not None:
                    app_log.warning("Cancelled blocking operation finished with %s", type(task.exception()).__name__)
                raise asyncio.CancelledError

    def spawn_job(self, job_id: str, kind: str, body: Callable[[], Awaitable[dict[str, Any]]]) -> asyncio.Task:
        """把一个作业体挂成 task 并登记进 ``self.jobs``(#108 取消时要能真的 cancel 它)。

        终态一律落 ``jobs`` 表并推 ``job`` 事件(``succeeded|failed|cancelled``,00 §7.5)。
        """
        async def run() -> None:
            self.store.job_start(job_id)
            try:
                result = await body()
            except asyncio.CancelledError:
                self.store.job_cancel(job_id, actor="system:job")
                self.events.emit("job", payload={"job_id": job_id, "kind": kind, "state": "cancelled"})
                raise
            except DiskFullError as e:
                # §2.8.8:作业体里的写失败同样**先判磁盘满** —— 落 `DISK_FULL`(不是 `INTERNAL`),
                # 带 free_mb 三数,`retryable=false`(备份/导出/清理作业盘满时自动重跑只会更满)。
                app_log.error("作业因磁盘满失败 job=%s kind=%s: %s", job_id, kind, e.message)
                err = {"code": "DISK_FULL", "message": e.message, "retryable": False, "needs_human": True,
                       "evidence": e.evidence()}
                self.store.job_finish(job_id, ok=False, error=err)
                self.events.emit("job", payload={"job_id": job_id, "kind": kind, "state": "failed", "error": err})
            except Exception as e:
                app_log.exception("作业失败 job=%s kind=%s: %s", job_id, kind, e)
                self.store.job_finish(job_id, ok=False, error={"code": "INTERNAL", "message": str(e)})
                self.events.emit("job", payload={"job_id": job_id, "kind": kind, "state": "failed",
                                                 "error": {"code": "INTERNAL", "message": str(e)}})
            else:
                self.store.job_finish(job_id, ok=True, result=result)
                self.events.emit("job", payload={"job_id": job_id, "kind": kind, "state": "succeeded", "result": result})
            finally:
                self.jobs.pop(job_id, None)

        task = self.jobs[job_id] = asyncio.create_task(run(), name=f"job:{job_id}")
        return task

    async def cancel_job(self, job_id: str) -> bool:
        """#108:真把在跑的 task cancel 掉。

        返回 **True = 确实 cancel 了一个在跑的 task**(库里的状态与 ``job`` 事件由作业体收尾时写,调用方不要重复发);
        **False = 没有在跑的 task**(队列里还没起、或纯同步作业),此时只改库、``job`` 事件由调用方发。
        """
        t = self.jobs.get(job_id)
        if t is not None and not t.done():
            t.cancel()
            await self._await_quietly(t, f"job {job_id}")
            return True
        self.store.job_cancel(job_id, actor="system:job")
        return False

    async def cleanup_job_body(self) -> dict[str, Any]:
        await self.run_blocking(self.mail.expire_delivery)
        rep = await self.run_blocking(self.maintenance.cleanup_once)
        return {"freed_mb": rep.freed_mb, "deleted": rep.deleted, "files_removed": rep.files_removed,
                "retention_days": rep.retention_days, "errors": rep.errors}

    async def calibrate_job_body(self, job_id: str, *, apply: bool = False, source: str = "manual",
                                 account_id: Optional[str] = None, channel: Optional[str] = None) -> dict[str, Any]:
        """#71 全局 / #25 单账号自校准的作业体。

        🔴 总控裁决(rulings R6-58 (ao)):**#25 与 #71 统一走 00 §11.21 [JOB] 的 `202 {job_id}`**
        (00 优先于 02 §3.4.6「#71 同步返回建议值」;02 #25 写的 `run_id` 字样同改 `job_id`)。
        """
        if account_id is None:
            return {"scope": "global", **self.calibrator.calibrate(apply=apply, source=source).as_dict()}
        value, evidence = self.calibrator.suggest_quota_mb(str(channel), now_ms=self.clock())
        # 单账号只量该通道的 quota_mb,并进 resource_pools.calibration_json.per_account;**不动 quota_json**
        self.store.pool_calibration_note(run_id=job_id, account_id=account_id, channel=str(channel),
                                         quota_mb=value, evidence=evidence)
        return {"scope": "account", "account_id": account_id, "channel": channel, "quota_mb": value, "evidence": evidence}

    async def cleanup_job(self) -> None:
        await self.run_blocking(self.mail.expire_delivery)
        rep = await self.run_blocking(self.maintenance.cleanup_once)
        app_log.info("保留期清理完成:释放 %.1f MB,删除 %s", rep.freed_mb, rep.deleted)
        await self.run_blocking(self.maintenance.incremental_vacuum)

    async def backup_job(self) -> None:
        path = await self.run_blocking(self.maintenance.backup_once)
        n = await self.run_blocking(self.maintenance.prune_backups)
        app_log.info("在线备份完成:%s(清理旧备份 %d 份)", path, n)

    async def outbox_retention(self) -> None:
        cutoff = self.clock() - self.cfg.events.ws_retention_hours * 3600 * 1000
        n = await asyncio.to_thread(self.store.purge_outbox_ws, cutoff)
        if n:
            app_log.info("events_outbox ws 行保留期清理 %d 行", n)
