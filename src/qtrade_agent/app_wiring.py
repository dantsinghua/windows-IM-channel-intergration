"""Construction of injected dependencies, account adapters and application services."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from typing import Any, Callable, Optional
from .accounts import AccountService, LoginFn, LoginProbeFn, PrepareLoginFn
from .adapters.base import Account
from .adapters.qidian.adapter import QidianAdapter, SendFn
from .adapters.qidian.maindb import MainDb
from .adapters.qidian.poll import QidianPoller
from .adapters.qidian.ui import QidianUi
from .adapters.qq import OneBotTransport, QQAdapter, QQHealth
from .adapters.qq.login import NapCatLoginBackend
from .adapters.wechat import WeChatWinAgent, WechatAdapter, WechatLoginFlow, WechatPoller
from .alerts import Alerts
from .bus.bus import Bus
from . import device_profiles as device_profiles_mod
from .config import AgentConfig
from .deployment_disks import DeploymentDiskReader
from .events import Events
from .gate import Gate
from .health import Health
from .healthloop import HealthLoop
from .hmac_inbound import HmacVerifier
from .maintenance import DiskProbe, MaintenanceService
from .media import Downloader, MediaStore, UrllibDownloader
from .monitor import JobsReclaimer, ProcReader, PublicEndpointProbe, Sampler
from .mail.service import MailService
from .pool import Pool
from .pool_calibrate import PoolCalibrator
from .pressure import MemoryWatermark
from .runtime import AdbBackend, AdbCliBackend, ContainerBackend, Runtime
from .runtime.runtime import Fs
from .scheduler import Scheduler
from .store import Store
from .netprobe import SocketLevelProbe
from .sysenv import DockerProxyApplier, WslEnvReader
from .timesync import Aligner, TimeSync
from .vault_client import Vault, WinAgentVault
from .webhook import HttpClient, UrllibHttp, WebhookDispatcher
from .wechat_slot import WechatSlot
from .winagent_client import Transport, WinAgentClient
from .workflow import WorkflowEngine

log = logging.getLogger("qtrade.app")

class AgentServices:
    def __init__(self, cfg: AgentConfig, *, db_path: Optional[str] = None, clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 sender: Optional[SendFn] = None, maindb_factory: Optional[Callable[[str, Account], MainDb]] = None,
                 qidian_private_commit=None,
                 wsl_gateway: Optional[str] = None, containers: Optional[ContainerBackend] = None, adb: Optional[AdbBackend] = None,
                 vault: Optional[Vault] = None, winagent_transport: Optional[Transport] = None, winagent_base_url: Optional[str] = None,
                 winagent_token: Optional[str] = None, fs: Optional[Fs] = None, login_fn: Optional[LoginFn] = None,
                 aligner: Optional[Aligner] = None, wsl_total_mb: Optional[int] = None, boot_poll_s: Optional[float] = None,
                 qq_transport_factory: Optional[Callable[[Account], OneBotTransport]] = None,
                 http: Optional[HttpClient] = None, disk: Optional[DiskProbe] = None, data_dir: Optional[str] = None,
                 imap_factory: Optional[Callable[[Any], Any]] = None, pop3_factory: Optional[Callable[[Any], Any]] = None,
                 smtp_factory: Optional[Callable[[Any], Any]] = None,
                 downloader: Optional[Downloader] = None, proc_reader: Optional[ProcReader] = None,
                 config_path: Optional[str] = None, net_probe: Optional[Any] = None,
                 docker_proxy: Optional[Any] = None, wsl_env_reader: Optional[Any] = None,
                 adbkeyboard_apk: Optional[str] = None, prepare_login_fn: Optional[PrepareLoginFn] = None,
                 login_probe_fn: Optional[LoginProbeFn] = None, qq_login_backend=None, deployment_disks: Optional[Any] = None):
        self.cfg, self.clock = cfg, clock
        self.wsl_gateway = wsl_gateway
        self.store = Store(db_path or cfg.db.path, clock=clock, out_merge_window_s=cfg.bus.out_merge_window_s, capture_text=cfg.messages.capture_text)
        self.health = Health(clock=clock)
        self.scheduler = Scheduler(clock=clock)
        self._sender, self._qidian_private_commit = sender, qidian_private_commit
        self._maindb_factory = maindb_factory
        self._containers, self._adb = containers, adb
        self._vault = vault
        self._wa_transport = winagent_transport
        self._wa_base_url, self._wa_token = winagent_base_url, winagent_token
        self._fs = fs
        self._login_fn, self._prepare_login_fn, self._login_probe_fn = login_fn, prepare_login_fn, login_probe_fn
        self._adbkeyboard_apk = adbkeyboard_apk
        self._aligner = aligner
        self._wsl_total_mb, self._boot_poll_s = wsl_total_mb, boot_poll_s
        self._qq_transport_factory, self._qq_login_backend = qq_transport_factory, qq_login_backend
        self._http = http
        self._disk, self._data_dir = disk, data_dir
        self._deployment_disks_arg = self.deployment_disks = deployment_disks
        self._imap_factory, self._pop3_factory, self._smtp_factory = imap_factory, pop3_factory, smtp_factory
        self._downloader = downloader
        self._proc_reader = proc_reader
        self.config_path = config_path
        self._net_probe_arg = self.net_probe = net_probe
        self._docker_proxy_arg, self._wsl_env_reader_arg = docker_proxy, wsl_env_reader
        self._wechat_next_due: dict[str, int] = {}
        self.jobs: dict[str, asyncio.Task] = {}
        self._blocking_tasks: set[asyncio.Task] = set()
        self.adapters: dict = {}
        self._started = False
        self._winagent_alert_settled = False
        self._winagent_detail_settled: set[str] = set()
        self._dockerd_alert_settled = False
        self._recovery_enabled = self._recovery_waiting = False
        self._recovery_task: Optional[asyncio.Task] = None
        self._collector_retry_at: Optional[float] = None
        self._collector_retry_delay = 5.0
        self._stop_task: Optional[asyncio.Task] = None
        self._stop_phase = "RUNNING"
        self._stop_pending: list[dict] = []
        self._stop_errors: list[dict] = []
        self._stop_started_at = 0.0

    def _wire_runtime(self, docker_factory):
        self.events = Events(self.store, queue_max=self.cfg.events.ws_queue_max)
        self.alerts = Alerts(self.events, clock=self.clock)
        self.pool = Pool(self.store, self.cfg, clock=self.clock, wsl_total_mb=self._wsl_total_mb)
        self.device_profiles = device_profiles_mod.load(self.cfg)
        self.winagent = WinAgentClient(self.cfg.winagent, transport=self._wa_transport, base_url=self._wa_base_url, token=self._wa_token, clock=self.clock)
        self.vault = self._vault if self._vault is not None else WinAgentVault(self.winagent)
        rt_kw = {} if self._boot_poll_s is None else {"boot_poll_s": self._boot_poll_s}
        real_host = self._adb is None and self._containers is None
        self.deployment_disks = self._deployment_disks_arg if self._deployment_disks_arg is not None else (
            DeploymentDiskReader(os.path.dirname(sys.executable if getattr(sys, "frozen", False) else __file__), self.data_dir,
                                 windows_probe=self.winagent.deployment_volume_probe)
            if real_host else None)
        self.wsl_env_reader = self._wsl_env_reader_arg or (WslEnvReader() if real_host else None)
        self.docker_proxy = self._docker_proxy_arg or (DockerProxyApplier() if real_host else None)
        self.net_probe = self._net_probe_arg or (
            SocketLevelProbe() if (real_host and self.cfg.probe.agent_probe_enabled) else None)
        adb_backend = self._adb or AdbCliBackend()
        self.runtime = Runtime(containers=self._containers or docker_factory(), adb=adb_backend, cfg=self.cfg, health=self.health,
                               alerts=self.alerts, store=self.store, clock=self.clock, fs=self._fs,
                               adbkeyboard_apk=self._adbkeyboard_apk, **rt_kw)
        self.poller = QidianPoller(store=self.store, events=self.events, alerts=self.alerts, cfg=self.cfg, h13_firing=self.health.h13_firing,
                                   clock=self.clock, maindb_factory=self._maindb_for_uid)
        return adb_backend

    def _wire_accounts(self, adb_backend, unwired_sender):
        qq_kw = {} if self._qq_transport_factory is None else {"transport_factory": self._qq_transport_factory}
        qq_kw["access_token_for"] = lambda acct: self.runtime.napcat_onebot_token(self.store.get_account_full(acct.id))
        qq_login_backend = self._qq_login_backend
        if qq_login_backend is None and self._containers is None:
            qq_login_backend = NapCatLoginBackend(token_for=self.runtime.napcat_webui_token,
                                                 read_png=self.runtime.read_napcat_qrcode)
        self.wechat_client = WeChatWinAgent(self.winagent)
        self.media = MediaStore(self.store, media_dir=os.path.join(self.data_dir, "media"), clock=self.clock,
                                downloader=self._downloader if self._downloader is not None else
                                UrllibDownloader(honor_env_proxy=self.cfg.net.honor_env_proxy,
                                                 wa_raw=self._wa_media_raw,
                                                 wa_media=self._wa_media_resource))
        self.wechat_poller = WechatPoller(store=self.store, events=self.events, client=self.wechat_client, cfg=self.cfg,
                                          wechat_cfg=self.cfg.wechat_adapter, clock=self.clock)
        self.wechat_poller.alerts = self.alerts
        real_backend = self._adb is None
        self.qidian_ui = QidianUi(adb=adb_backend, store=self.store, alerts=self.alerts, clock=self.clock,
                                  private_commit=self._qidian_private_commit,
                                  on_default_profile=lambda aid, ver: self.accounts.note_default_profile(aid, ver))
        sender = self._sender or (self.qidian_ui.send if real_backend or callable(self.qidian_ui.private_commit) else unwired_sender)
        login_fn = self._login_fn or (
            self.qidian_ui.login_fn(on_self_uid=lambda aid, uid: self.accounts.note_self_uid(aid, uid))
            if real_backend else None)
        prepare_login_fn = self._prepare_login_fn or (self.qidian_ui.prepare_login_fn() if real_backend else None)
        login_probe_fn = self._login_probe_fn or (self.qidian_ui.login_probe_fn() if real_backend else None)
        self.adapters = {
            "qidian": QidianAdapter(self.poller, sender=sender, store=self.store),
            "qq": QQAdapter(store=self.store, events=self.events, cfg=self.cfg, qq_cfg=self.cfg.qq, clock=self.clock, **qq_kw),
            "wechat": WechatAdapter(self.wechat_poller, client=self.wechat_client, store=self.store,
                                    media_put=self._wechat_screenshot_media),
        }
        self.gate = Gate(self.store)
        self.bus = Bus(store=self.store, events=self.events, adapters=self.adapters, cfg=self.cfg, clock=self.clock, gate=self.gate)
        from .api.app import load_capabilities
        caps, _ = load_capabilities()
        self.accounts = AccountService(store=self.store, events=self.events, pool=self.pool, runtime=self.runtime, vault=self.vault, cfg=self.cfg,
                                       adapters=self.adapters, health=self.health, clock=self.clock, login_fn=login_fn,
                                       caps_by_op={c["op"]: c for c in caps}, prepare_login_fn=prepare_login_fn, login_probe_fn=login_probe_fn,
                                       qq_login_backend=qq_login_backend)
        self.accounts._alerts = self.alerts
        self.accounts._bus = self.bus
        self.pressure = MemoryWatermark(store=self.store, accounts=self.accounts, alerts=self.alerts, cfg=self.cfg, clock=self.clock)
        self.accounts.pressure = self.pressure
        self.wechat_slot = WechatSlot(store=self.store, events=self.events, cfg=self.cfg, clock=self.clock, client=self.wechat_client,
                                      wechat_cfg=self.cfg.wechat_adapter, purge=self.runtime._purge_ephemeral,
                                      transition=self.accounts.transition)
        self.wechat_login = WechatLoginFlow(store=self.store, client=self.wechat_client, slot=self.wechat_slot, cfg=self.cfg,
                                            transition=self.accounts.transition, clock=self.clock)
        self.accounts._wechat_slot = self.wechat_slot
        self.accounts._wechat_login = self.wechat_login

    def _wire_services(self):
        self.healthloop = HealthLoop(store=self.store, runtime=self.runtime, accounts=self.accounts, alerts=self.alerts, health=self.health,
                                     cfg=self.cfg, clock=self.clock)
        self.healthloop.wechat_adapter = self.adapters["wechat"]
        self.healthloop.wechat_poller = self.wechat_poller
        self.healthloop.wechat_client = self.wechat_client
        self.qqhealth = QQHealth(adapter=self.adapters["qq"], store=self.store, alerts=self.alerts, cfg=self.cfg, clock=self.clock,
                                 busy=lambda aid: self.accounts.busy(aid) or self.accounts.qq_login_pending(aid),
                                 on_login_required=self._qq_login_required,
                                 on_recovery=self._qq_recovered)
        self.timesync = TimeSync(self.winagent, health=self.health, alerts=self.alerts, clock=self.clock, aligner=self._aligner, on_resume=self.on_host_resume)
        self.http = self._http if self._http is not None else UrllibHttp(honor_env_proxy=self.cfg.net.honor_env_proxy)
        self.webhooks = WebhookDispatcher(self.store, http=self.http, secret_provider=self._vault_secret, cfg=self.cfg.webhook,
                                          alerts=self.alerts, clock=self.clock)
        self.events.on_emit = self._fanout_webhooks
        self.maintenance = MaintenanceService(self.store, cfg=self.cfg.retention, backup=self.cfg.backup, data_dir=self.data_dir,
                                              disk=self._disk, alerts=self.alerts, clock=self.clock,
                                              media_orphan_grace_h=self.cfg.media.orphan_grace_h,
                                              ws_retention_hours=self.cfg.events.ws_retention_hours)
        self.store.write_guard = self.maintenance.guard_write
        self.media.write_guard = self.maintenance.guard_write
        self.media._disk_allows = lambda: self.maintenance.media_downloads_allowed
        self.media._ingest_allows = lambda: self.maintenance.ingest_allowed
        self.sampler = Sampler(self.store, reader=self._proc_reader, data_dir=self.data_dir, clock=self.clock, disk=self._disk)
        self.reclaimer = JobsReclaimer(self.store, reclaim_after_s=self.cfg.jobs.reclaim_after_s,
                                       events=self.events, clock=self.clock)
        self.endpoint_probe = PublicEndpointProbe(self.store, http=self.http, events=self.events,
                                                  urls=self.cfg.api.public_ip_probe_urls,
                                                  interval_s=self.cfg.api.public_ip_check_interval_s, clock=self.clock)
        self.calibrator = PoolCalibrator(self.store, cfg=self.cfg.calib, pool=self.pool, events=self.events, clock=self.clock)
        self.workflows = WorkflowEngine(self.store, bus=self.bus, events=self.events, http=self.http, clock=self.clock,
                                        webhook_timeout_ms=self.cfg.webhook.webhook_timeout_ms)
        self.hmac = HmacVerifier(self.store, secret_provider=self._vault_secret, cfg=self.cfg.hmac, clock=self.clock)
        self.mail = MailService(self.store, self.cfg.mail, clock=self.clock, alerts=self.alerts, secret_of=self._mail_secret,
                                imap_factory=self._imap_factory or self._real_imap, pop3_factory=self._pop3_factory or self._real_pop3,
                                smtp_factory=self._smtp_factory or self._real_smtp, disk_state=lambda: self.maintenance.level)
        self.store.delivery_media_dir = self.media.media_dir
        self.store.delivery_messages_days = self.cfg.retention.messages_days
        self.store.delivery_media_days = self.cfg.retention.media_days
        self.events.on_committed = self._observe_committed_message

    def _initialize_reporting(self):
        # Only the institution collector owns Xunjia transport and configuration.
        from .ossbox.collector_settings import CollectorReportingSettings
        self.oss_start_error = ""
        seed = {"base_url": "https://its-relay.yingmi.cn"}
        try:
            from pathlib import Path
            network = Path(os.environ.get("XUNJIA_INSTITUTION_CONFIG", ""))
            if network.is_file() and network.stat().st_size <= 65536:
                metadata = json.loads(network.read_text())
                if isinstance(metadata, dict):
                    from relay.file_gateway_connection import resolve_tls_files
                    metadata = resolve_tls_files(metadata, network.parent)
                    seed.update({key: metadata[key] for key in ("client_cert_file", "client_key_file", "ca_file") if key in metadata})
        except (OSError, ValueError, TypeError):
            log.warning("Collector seed metadata unavailable; local configuration remains editable")
        self.collector_reporting_settings = CollectorReportingSettings(self.store, self.vault, seed=seed)
        self.xunjia_v22_host = None
        self.scheduler.register("collector_reporting_recovery", 5, self._collector_recovery_tick)
