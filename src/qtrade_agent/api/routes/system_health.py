from __future__ import annotations
import asyncio
import math
import os
from typing import Any, Optional

from .. import app as api, routes_ext as extension
from ... import __version__ as AGENT_VERSION
from ...events import iso8601
from ..auth import is_unauth_health_source
from ..http import ApiError, Request, _json_or_empty, accepted_job, read_authorized_json, reject_invalid
from ..routes_ext import _audit


async def _deployment_disk_snapshot(agent) -> tuple[list[dict[str, Any]], Optional[str]]:
    """#72/#77 共用 reader 自带的缓存；未知时不以 WSL 虚拟盘余量兜底。"""
    reader = getattr(agent, "deployment_disks", None)
    if reader is None:
        return [], "deployment_disk_reader_unavailable"
    try:
        observed = await reader.snapshot()
        disks, error = observed.get("disks") or [], observed.get("error")
        if error or not disks:
            return [], error or "deployment_disks_unavailable"
        for disk in disks:
            free = disk["free_mb"]
            if isinstance(free, bool) or not isinstance(free, (int, float)) or not math.isfinite(free) or free < 0:
                raise ValueError("invalid_disk_measurement")
        return disks, None
    except Exception:
        return [], "deployment_disk_probe_failed"


def register(app, prefix, agent, cfg, caps, caps_version, _principal):
    # ------------------------------------------------------------------ system
    ACCOUNT_HEALTH_CODES = {"H04": "H04_CONTAINER_EXITED", "H05": "H05_BOOT_INCOMPLETE", "H06": "H06_ADB_OFFLINE",
                            "H07": "H07_SCRCPY_STALLED", "H08": "H08_NAPCAT_HEARTBEAT_LOST"}

    def _per_account_checks() -> dict[str, dict[str, str]]:
        """``#72 checks.accounts``:每账号的 H04/H05/H06/H07/H08(01 §2.7.3.4 的五个状态点)。

        判据与全局 ``checks`` 同源:该码在 ``alerts.active`` 里对 ``subject='account:<id>'`` 有行 ⇒ ``firing``;
        该健康项**跑过**(健康循环的 ``last[…]`` 里有这个账号)⇒ ``ok``;否则 ``unknown``。
        H07(04 H07 / R6-69:前台账号 scrcpy-server 进程存活 + 视频 / 控制两条 socket 未 EOF;「没有帧」不算故障)
        按画面流执行体的通道现状给:前台且健康 ⇒ ``ok``;后台 / 没人在看 / 执行体未装配 ⇒ 不检查 ⇒ ``unknown``。
        """
        firing = {(code, subject) for code, subject in agent.alerts.active}
        channels = getattr(getattr(agent, "stream_backend", None), "channels", None) or {}
        ran = {code: set(agent.healthloop.last[code]) for code in ("H04", "H05", "H06")}
        ran["H07"] = {aid for aid, ch in channels.items() if getattr(ch, "h07_ok", lambda: False)()}
        ran["H08"] = set(agent.qqhealth.last) if getattr(agent, "qqhealth", None) else set()
        out: dict[str, dict[str, str]] = {}
        for aid in (row["id"] for row in agent.store.list_accounts()):
            out[aid] = {h: ("firing" if (code, f"account:{aid}") in firing else ("ok" if aid in ran[h] else "unknown"))
                        for h, code in ACCOUNT_HEALTH_CODES.items()}
        return out

    @app.get(f"{prefix}/system/version")
    async def system_version(request: Request):
        _principal(request, "read")
        sv = agent.store.con.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        versions: dict[str, Optional[str]] = {"kernel": None, "docker": None, "distro": None}
        read_versions = getattr(agent.wsl_env_reader, "versions", None)
        if callable(read_versions):
            try:
                observed = await asyncio.wait_for(read_versions(), timeout=12)
                if isinstance(observed, dict):
                    for key in versions:
                        value = observed.get(key)
                        if isinstance(value, str) and value.strip():
                            versions[key] = value.strip()
            except Exception:
                api.log.debug("系统版本只读探测未成功")
        return {"ok": True, "agent": {"version": AGENT_VERSION}, "api_version": cfg.api.api_version, "capabilities_version": caps_version,
                "schema_version": sv, "winagent": {"version": agent.health.winagent_version, "online": agent.health.winagent_online},
                **versions, "kernel_state": None, "wsl": None, "wsl_state": None, "images": {}}

    @app.get(f"{prefix}/system/health")
    async def system_health(request: Request):
        host = request.client.host if request.client else None
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            _principal(request, "read")
            db_mb, wal_mb = agent.store.db_size_mb()
            running = agent.store.con.execute("SELECT COUNT(*) FROM accounts WHERE state='running' AND deleted_ms IS NULL").fetchone()[0]
            total = agent.store.con.execute("SELECT COUNT(*) FROM accounts WHERE deleted_ms IS NULL").fetchone()[0]
            disks, _ = await _deployment_disk_snapshot(agent)
            disk_free_mb = min((d["free_mb"] for d in disks if "data" in (d.get("roles") or [])), default=None)   # 02 #72/B-35:数据盘，不取其它应用卷的最小值
            full_poll = getattr(agent, "qidian_full_poll", None)
            return {"ok": True, **({"qidian_full_poll": full_poll.status()} if full_poll is not None else {}), "agent": {"version": AGENT_VERSION, "api_version": cfg.api.api_version, "uptime_s": agent.health.uptime_s(),
                                          "db_mb": db_mb, "wal_mb": wal_mb},
                    "dockerd": agent.health.dockerd_ok,
                    "winagent": {"online": agent.health.winagent_online, "version": agent.health.winagent_version, "user_agent": agent.health.user_agent_online},
                    "accounts": {"running": running, "n": total}, "disk_free_mb": disk_free_mb,
                    "checks": {"H13": "firing" if agent.health.h13_firing() else ("ok" if agent.timesync.last_probe_ms else "unknown"),
                               "H02": "unknown" if agent.health.winagent_online is None else ("ok" if agent.health.winagent_online else "firing"),
                               "H03": "unknown" if agent.health.dockerd_ok is None else ("ok" if agent.health.dockerd_ok else "firing"),
                               **agent.healthloop.checks(),
                               "H24": "unknown" if agent.pressure.level == "unknown" else ("ok" if agent.pressure.level == "ok" else "firing"),
                               # 01 §2.7.3.4 运行时 Tab 要的 per-account 维度:H04/H05/H06/H07/H08 本来就是
                               # `subject=account:<id>` 级别的健康项(02 §3.7),而 #72 原来只给全局映射。
                               # 全局那几个键**原样保留**(02 为准),per-account 作为**补充子键**挂在 checks.accounts 下。
                               "accounts": _per_account_checks()},
                    "mem": {"level": agent.pressure.level, "avail_mb": agent.pressure.avail_mb},
                    "alerts": [{"code": a.code, "subject": a.subject, "severity": a.severity, "count": a.count} for a in agent.alerts.active.values()],
                    "scheduler": agent.scheduler.snapshot()}
        if is_unauth_health_source(host, cfg.api.unauth_health_sources, agent.wsl_gateway):
            return agent.health.summary()
        raise ApiError(401, "UNAUTHORIZED", "该来源须带令牌", reason="missing_token")

    @app.get(f"{prefix}/capabilities")
    async def capabilities(request: Request, channel: Optional[str] = None):
        _principal(request, "read")
        items = caps if not channel else [c for c in caps if c["channels"].get(channel) == "supported"]
        return {"ok": True, "capabilities_version": caps_version, "data": items}      # §3.4 通用:列表一律 data(R6-53)


def register_metrics(app, prefix, agent, _principal):
    # ------------------------------------------------------------------ #70 / #71 资源预检与自校准
    @app.post(f"{prefix}/resources/precheck")
    async def resources_precheck(request: Request):
        """#70,级别 R:``{channel}`` → ``{can_add, reason, alternatives}``(不占额度)。"""
        _, body = await read_authorized_json(request, _principal, "read", _json_or_empty)
        channel = body.get("channel")
        reject_invalid(channel not in ("qidian", "qq", "wechat"),
                       "/channel", "bad_channel", "channel 须为 qidian|qq|wechat")
        can, reason, alts = agent.pool.can_add(channel)
        return {"ok": True, "can_add": can, "reason": reason, "alternatives": alts}

    @app.post(f"{prefix}/resources/calibrate")
    async def resources_calibrate(request: Request):
        """#71,级别 A:``{apply:false}`` 只算建议值;``apply=true`` 写回 ``resource_pools``(``quota_auto_lower=false`` 时只上调)。

        🔴 **总控裁决(rulings R6-58 (ao)):按 00 §11.21 [JOB] 统一走 ``202 {job_id}``**(00 优先于 02 §3.4.6
        「返回建议值」的同步写法);结果经 #107 ``GET /jobs/{job_id}`` 取,终态推 ``job`` 事件。"""
        p, body = await read_authorized_json(request, _principal, "admin", _json_or_empty)
        apply = bool(body.get("apply", False))
        job_id = agent.store.job_create(kind="resources_calibrate", actor=p.actor, params={"apply": apply, "scope": "global"})
        agent.spawn_job(job_id, "resources_calibrate", lambda: agent.calibrate_job_body(job_id, apply=apply, source="manual"))
        return accepted_job(job_id)

    # ------------------------------------------------------------------ #77 / #81 / #102 / #109 系统
    @app.get(f"{prefix}/system/metrics")
    async def system_metrics(request: Request):
        """#77,级别 R:当前快照(E-19)。``disk_watermark`` 是 **R6-30 的扁平两键**
        (``last_cleanup_at`` / ``last_cleanup_freed_mb``,不嵌套 ``last_cleanup`` 子对象)。"""
        _principal(request, "read")
        snap = agent.pool.snapshot()
        budget = [{"id": r["id"], "quota_mb": int(r["quota_mb"]), "rss_mb": None, "drift_pct": None}
                  for r in agent.store.list_accounts() if r["state"] == "running"]
        # 01 §2.7.2a 右栏 CPU 要「每容器/每进程 cpu_pct」,而 02 #77 的 ours.procs 只有三个内存键。
        # 这里**保留 02 的三个内存键不动**(02 为准),另补 `procs_detail:[{name, rss_mb, cpu_pct}]`;
        # monitor 采样(health_samples 的写入方)本期没人做 ⇒ 值一律 null,**不编造**(04 §2.4.5)。
        proc_names = ("agent", "winagent", "console")
        watermark = dict(agent.maintenance.watermark_snapshot())
        watermark.setdefault("vhdx_grown_mb", None)       # 02 #77 列了这一键;VHDX 增量没有采集执行体 ⇒ null
        watermark.update(scope="deployment_volumes", runtime_level=watermark["level"])
        hardware = _hardware_snapshot()
        disks, error = await _deployment_disk_snapshot(agent)
        hardware.update(disks=disks, disk_source_error=error)
        free = min((disk["free_mb"] for disk in disks), default=None)
        watermark.update(free_mb=free, level=agent.maintenance.disk_level(free) if free is not None else "unknown")
        return {"ok": True, "disk_watermark": watermark,
                "mem_watermark": {"level": agent.pressure.level, "avail_mb": agent.pressure.avail_mb,
                                  "lru_suggest": agent.pressure.lru_suggest() if agent.pressure.blocked() else []},
                "budget_vs_actual": budget, "pools": snap["pools"], "realtime": snap["realtime"],
                "hardware": hardware,
                "ours": {"procs": {f"{name}_mb": None for name in proc_names},
                         "procs_detail": [{"name": name, "rss_mb": None, "cpu_pct": None} for name in proc_names],
                         # 02 #77 的 `ours.accounts[]` 列的是 anon_mb/current_mb/cpu_pct/quota_mb
                         # (`rss_mb` 是 budget_vs_actual 那一组的键);采样缺失时一律 null,不编造
                         "accounts": [{"id": b["id"], "quota_mb": b["quota_mb"], "anon_mb": None, "current_mb": None,
                                       "rss_mb": None, "cpu_pct": None} for b in budget],
                         "wechat": {"chatlog_mb": None, "wechat_pc_mb": None},      # 微信侧体积没有采集方(04 §2.4.5)
                         "storage": _storage_snapshot()}}

    def _hardware_snapshot() -> dict[str, Any]:
        """#77 的 ``hardware`` 组(整机):``{mem, cpu, disks}``。

        数据源 = monitor 采样器的 ``ProcReader``(读 ``/proc/meminfo``);拿不到的项一律 ``null``,
        ``vmmem_mb`` 是 Windows 侧的量、Agent 这边根本没有来源 ⇒ 恒 ``null``(04 §2.4.5「不编造」)。
        """
        reader = getattr(agent.sampler, "_reader", None)
        mem: dict[str, Any] = {"total_mb": None, "used_mb": None, "avail_mb": agent.pressure.avail_mb, "vmmem_mb": None}
        load_pct: Optional[float] = None
        if reader is not None:
            try:
                raw = reader.meminfo() or {}         # 键 = /proc/meminfo 原名(MemTotal/MemAvailable),单位已换算成 MB
                total, avail = raw.get("MemTotal"), raw.get("MemAvailable")
                mem["total_mb"] = total
                mem["avail_mb"] = avail if avail is not None else mem["avail_mb"]
                mem["used_mb"] = round(total - avail, 1) if (total is not None and avail is not None) else None
            except Exception as e:
                api.log.debug("#77 读整机内存失败:%s", e)
            try:
                load_pct = reader.cpu_pct()
            except Exception:
                load_pct = None
        return {"mem": mem, "cpu": {"logical_cores": os.cpu_count(), "load_pct": load_pct}, "disks": []}

    def _storage_snapshot() -> dict[str, Any]:
        """#77 的 ``ours.storage``:只报**量得到**的两项(agent.db、media),其余无采集方 ⇒ ``null``。"""
        try:
            sizes = agent.maintenance.sizes()
        except Exception:
            sizes = {}
        return {"db_mb": sizes.get("db_size_mb"), "media_mb": sizes.get("media_size_mb"),
                "mail_mb": None, "accounts_mb": None, "backup_mb": None, "vhdx_mb": None}

    @app.post(f"{prefix}/system/backup")
    async def system_backup(request: Request):
        """#81,级别 A:立即在线备份 → ``{path, size}``。"""
        _principal(request, "admin")
        path = await agent.run_blocking(agent.maintenance.backup_once)
        await agent.run_blocking(agent.maintenance.prune_backups)
        return {"ok": True, "path": path, "size": os.path.getsize(path) if os.path.exists(path) else 0}

    @app.get(f"{prefix}/system/public-endpoint")
    async def system_public_endpoint(request: Request):
        """#102,级别 R:E-3 自报公网出口。``[api] public_ip_check_interval_s`` 默认 0=关 ⇒ 未探过时三个值为 null。"""
        _principal(request, "read")
        st = agent.store.settings_get("system.public_endpoint") or {}
        return {"ok": True, "public_ip": st.get("public_ip"), "public_ip_v6": st.get("public_ip_v6"),
                "configured_domain": agent.store.settings_get(api.API_PUBLIC_DOMAIN_KEY),
                "checked_at": iso8601(st["checked_ms"]) if st.get("checked_ms") else None,
                "changed_at": iso8601(st["changed_ms"]) if st.get("changed_ms") else None,
                "probe": {"url": st.get("probe_url"), "unreachable_rounds": int(st.get("unreachable_rounds") or 0)}}


def register_notice(app, agent, cfg, P, principal, json_or_empty):
    # ================================================================== #86 / #87 合规告知
    def _notice() -> dict[str, Any]:
        st = agent.store.settings_get("compliance.notice") or {}
        return {"notice_version": str(st.get("notice_version") or extension.DEFAULT_NOTICE_VERSION),
                "text": str(st.get("text") or extension.DEFAULT_NOTICE_TEXT)}

    def notice_version(body):
        version = body.get("notice_version")
        reject_invalid(not isinstance(version, str) or not version.strip(),
                       "/notice_version", "bad_notice_version", "notice_version 必填")
        return version.strip()

    @app.get(f"{P}/system/notice")
    async def get_notice(request: Request):
        """#86,级别 R(**loopback 免鉴权**:首启还没有令牌时也要能显示告知页,与 #72 同一套来源判定)。"""
        auth = request.headers.get("Authorization", "")
        host = request.client.host if request.client else None
        if auth.lower().startswith("bearer ") or not is_unauth_health_source(host, cfg.api.unauth_health_sources, agent.wsl_gateway):
            principal(request, "read")
        st = agent.store.settings_get("compliance.ack") or {}
        return {"ok": True, **_notice(), "ack_ms": st.get("ack_ms"), "acked_at": extension._iso(st.get("ack_ms")),
                "acked_version": st.get("notice_version")}

    @app.put(f"{P}/system/notice")
    async def put_notice(request: Request):
        """#86 的写半(02 只给了读半;文案要能随发行版更新,否则「版本升级后需重新勾选」无从触发),级别 **A**。
        ``{notice_version, text}``;换了版本即视为需要重新勾选(#87 会因版本不符而拒)。"""
        p, body = await read_authorized_json(request, principal, "admin", json_or_empty)
        version, text = notice_version(body), body.get("text")
        reject_invalid(not isinstance(text, str) or not text.strip(), "/text", "bad_text", "text 必填")
        agent.store.settings_set("compliance.notice", {"notice_version": version, "text": text}, actor=p.actor)
        _audit(agent, p, "settings.update", detail={"group": "compliance", "notice_version": version})
        return {"ok": True, **_notice()}

    @app.post(f"{P}/system/notice/ack")
    async def ack_notice(request: Request):
        """#87,级别 A:``{notice_version}`` → 写 ``settings compliance.ack_ms / compliance.notice_version``。
        版本与当前文案不符 ⇒ ``400``(升级后必须重新勾选的就是这一条)。"""
        p, body = await read_authorized_json(request, principal, "admin", json_or_empty)
        cur = _notice()["notice_version"]
        version = notice_version(body)
        if version != cur:
            raise ApiError(400, "INVALID_ARGS", f"告知文案已更新到 {cur},请重新阅读并勾选", reason="notice_version_stale",
                           extra={"details": [{"pointer": "/notice_version"}], "notice_version": cur})
        now = agent.clock()
        agent.store.settings_set("compliance.ack", {"ack_ms": now, "notice_version": cur}, actor=p.actor)
        _audit(agent, p, "settings.update", detail={"group": "compliance", "op": "ack", "notice_version": cur})
        return {"ok": True, "notice_version": cur, "ack_ms": now, "acked_at": extension._iso(now)}
