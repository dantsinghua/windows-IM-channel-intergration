from __future__ import annotations
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .. import alerts as A, svc
from ..errors import INVALID_ARGS, WaError
from ..netprobe import PROBE_KINDS, ProbeTargetSpec, lan_remote_cidrs
from ..svc import (
    ACTOR_AGENT, ROLE_AGENT, ROLE_CONSOLE, ROLE_INSTALLER, TIMEOUT_S, accepted, authorized, fail,
    wa_response,
)


def register(app: FastAPI, d: svc.SvcDeps, auth, via_pipe, call_user) -> None:
    # ================================================================== #13~#16 net / probe
    @app.get("/wa/v1/net")
    @authorized(auth, (ROLE_AGENT, ROLE_CONSOLE, ROLE_INSTALLER), action="net")
    async def net(request: Request):                                              # type: ignore[no-untyped-def]
        return d.netprobe.snapshot()

    @app.post("/wa/v1/probe")
    async def probe(request: Request):                                            # type: ignore[no-untyped-def]
        """#14:跑 **Windows 侧**目标 → ``202 {run_id}``;``{mode:'sample'}`` 走 C-1 实测采样(04 §2.8.4)。"""
        try:
            auth(request, (ROLE_AGENT, ROLE_CONSOLE, ROLE_INSTALLER), action="probe")
            body = await svc._json(request)
            if body.get("mode") == "sample":
                out = await d.netprobe.sample_connections(pid_names=tuple(body.get("pid_names") or ()),
                                                          duration_s=body.get("duration_s"))
                return JSONResponse(out, status_code=200)
            specs = [ProbeTargetSpec(**t) for t in (body.get("targets") or [])]
            run_id = await d.netprobe.probe_run(specs, trigger=str(body.get("trigger") or "manual"))
        except (WaError, TypeError) as e:
            if isinstance(e, TypeError):
                return fail(WaError(INVALID_ARGS, f"targets 字段不合法:{e}", reason="bad_targets"), request)
            return fail(e, request)
        return JSONResponse({"run_id": run_id}, status_code=202)

    @app.get("/wa/v1/probes")
    async def probes_get(request: Request, run_id: Optional[str] = None, latest: int = 0,
                         kind: str = "result", since: Optional[int] = None, limit: int = 200,
                         channel: Optional[str] = None, adopted: Optional[bool] = None):   # type: ignore[no-untyped-def]
        """#15 ``?run_id=`` / ``?latest=1`` 读 ``probe_results``;**``?kind=observed`` 读 ``probe_targets_observed``**。

        ``kind=observed`` 是整合裁决 (ci) 补的上游缺口:02 #76b 要 Agent 做的
        ``GET /system/probes?kind=observed``(04 §3.4)在 ``/wa/v1`` 侧原本无入口,Agent 只能回 503。
        令牌与执行体**沿用本端点(#15)的 A/C/I + svc**,不另开一格。
        行原样带 ``id``(= ``observed_ids`` 的稳定 id,裁决 (ch))与派生的 ``in_config``。
        """
        try:
            auth(request, (ROLE_AGENT, ROLE_CONSOLE, ROLE_INSTALLER), action=f"probes.read.{kind}")
            if kind not in PROBE_KINDS:
                raise WaError(INVALID_ARGS, f"kind 必须是 {PROBE_KINDS} 之一", reason="bad_kind")
        except WaError as e:
            return fail(e, request)
        if kind == "observed":
            return {"observed": d.netprobe.read_observed(since=since, limit=limit, channel=channel, adopted=adopted),
                    "targets": d.netprobe.probe_targets()}
        return {"results": d.netprobe.read_results(run_id=run_id, latest=bool(latest))}

    @app.put("/wa/v1/probes")
    async def probes_put(request: Request):                                       # type: ignore[no-untyped-def]
        """#16:Agent 回写探测结果(C-31:``probe_results`` 只在 winagent.db 一份)。

        ``{kind:"observed", rows:[…]}`` 时改落 ``probe_targets_observed``(04 §3.4 逐字)——
        实测采样的**唯一写入口**:WinAgent 的 ``POST /probe {mode:'sample'}`` 只返回不落库,
        三侧(容器/WSL/Windows)的候选都由 Agent 聚合后经这里写一次,否则 ``hits`` 会被算两遍。
        """
        try:
            auth(request, (ROLE_AGENT,), action="probes.write")
            body = await svc._json(request)
            kind = str(body.get("kind") or "result")
            if kind not in PROBE_KINDS:
                raise WaError(INVALID_ARGS, f"kind 必须是 {PROBE_KINDS} 之一", reason="bad_kind")
            if kind == "observed":
                n = d.netprobe.write_observed(list(body.get("rows") or body.get("results") or []))
                return {"written": n, "kind": "observed"}
            n = d.netprobe.write_results(str(body["run_id"]), list(body.get("results") or body.get("rows") or []),
                                         trigger=str(body.get("trigger") or "manual"))
        except KeyError as e:
            return fail(WaError(INVALID_ARGS, f"缺少字段 {e}", reason="missing_field"), request)
        except WaError as e:
            return fail(e, request)
        return {"written": n}

    @app.put("/wa/v1/probes/adopt")
    @wa_response()
    async def probes_adopt(request: Request):                                     # type: ignore[no-untyped-def]
        """**把实测采样候选采纳为正式探测目标**(整合裁决 (ci) 补的第二个上游缺口;02 #76b 的 WinAgent 半)。

        ``{observed_ids:[…]}`` → 写选中行 ``adopted_ms`` + 更新 ``settings['probe.targets']``
        → ``{adopted:[…], targets:[…], hosts_by_channel:{…}}``。
        令牌与执行体沿用同类写端点 ``#16 PUT /wa/v1/probes`` 的 **A + svc**
        (控制台经 Agent 调,不直连 17610,C-32/C-03/R-07)。
        ``observed_ids`` 是**采纳后的全集**(04 §2.8.4「替换整表不追加」),空数组 = 清空正式目标表。
        """
        auth(request, (ROLE_AGENT,), action="probes.adopt")
        body = await svc._json(request)
        if "observed_ids" not in body:
            raise WaError(INVALID_ARGS, "缺少 observed_ids(02 #76b 的入参;不收 targets,见整合裁决 (cg))",
                          reason="missing_observed_ids")
        raw = body["observed_ids"]
        if not isinstance(raw, list) or any(not isinstance(i, int) or isinstance(i, bool) for i in raw):
            raise WaError(INVALID_ARGS, "observed_ids 必须是整数数组(行的稳定 id = probe_targets_observed.id)",
                          reason="bad_observed_ids")
        out = d.netprobe.adopt(raw, actor=ACTOR_AGENT)
        return out

    # ================================================================== #17 / #45 firewall(唯一拥有者)
    @app.post("/wa/v1/firewall/ensure")
    async def firewall_ensure(request: Request):                                  # type: ignore[no-untyped-def]
        try:
            role = auth(request, (ROLE_CONSOLE, ROLE_INSTALLER), action="firewall.ensure")
            body = await svc._json(request)
            lan, remote = bool(body.get("lan")), body.get("lan_remote")
            if lan and role == ROLE_CONSOLE:
                lan_remote_cidrs(remote)
                auth(request, (ROLE_CONSOLE,), action="firewall.ensure.lan", require_elevation=True)
            return d.netprobe.firewall_ensure(lan=lan, lan_remote=remote)
        except WaError as e:
            return fail(e, request)

    @app.delete("/wa/v1/firewall")
    async def firewall_delete(request: Request, lan: int = 0):                    # type: ignore[no-untyped-def]
        auth(request, (ROLE_CONSOLE, ROLE_INSTALLER), action="firewall.delete", require_elevation=bool(lan))
        return d.netprobe.firewall_delete(lan=bool(lan))

    # ================================================================== #18 / #19 power
    @app.get("/wa/v1/power")
    @authorized(auth, (ROLE_AGENT, ROLE_CONSOLE), action="power.status")
    async def power_get(request: Request):                                        # type: ignore[no-untyped-def]
        return d.power.status()

    @app.post("/wa/v1/power/keepawake")
    async def power_keepawake(request: Request):                                  # type: ignore[no-untyped-def]
        """#19 **混合端点**:``svc``(``ES_SYSTEM_REQUIRED`` + powercfg)+ ``user``(``ES_DISPLAY_REQUIRED``)。

        ``ES_DISPLAY_REQUIRED`` 在 Session 0 无效,必须由会话代理发;会话代理不在线时 display 半降级(不整单失败)。
        """
        try:
            auth(request, (ROLE_CONSOLE,), action="power.keepawake")
            body = await svc._json(request)
            out = d.power.apply(str(body.get("mode") or d.cfg.wechat.keep_awake_mode))
        except WaError as e:
            return fail(e, request)
        display = {"applied": False, "reason": "user_agent_offline"}
        if out["mode"] != "off" and d.hub.user_agent_online:
            try:
                display = await via_pipe("power.display", {"on": True}, timeout_s=TIMEOUT_S["health"], request=request)
            except WaError as e:
                display = {"applied": False, "reason": e.code}
        out["display"] = display
        return out

    # ================================================================== #20~#25 wsl(纯 user / 混合)
    @app.get("/wa/v1/wsl/status")
    async def wsl_status(request: Request):                                       # type: ignore[no-untyped-def]
        return await call_user(request, "wsl.status", (ROLE_AGENT, ROLE_CONSOLE))

    @app.post("/wa/v1/wsl/start")
    async def wsl_start(request: Request):                                        # type: ignore[no-untyped-def]
        return await call_user(request, "wsl.start", (ROLE_CONSOLE,))

    @app.post("/wa/v1/wsl/stop")
    async def wsl_stop(request: Request):                                         # type: ignore[no-untyped-def]
        return await call_user(request, "wsl.stop", (ROLE_CONSOLE,))

    @app.post("/wa/v1/wsl/restart")
    @wa_response(accepted)
    async def wsl_restart(request: Request):                                      # type: ignore[no-untyped-def]
        auth(request, (ROLE_AGENT, ROLE_CONSOLE), action="wsl.restart")
        body = await svc._json(request)
        return await via_pipe("wsl.restart", {"mode": body.get("mode") or "terminate",
                                             "confirm": bool(body.get("confirm"))},
                             timeout_s=TIMEOUT_S["wsl"], request=request)

    @app.get("/wa/v1/wsl/config")
    async def wsl_config_get(request: Request):                                   # type: ignore[no-untyped-def]
        return await call_user(request, "wsl.config.get", (ROLE_AGENT, ROLE_CONSOLE))

    @app.put("/wa/v1/wsl/config")
    async def wsl_config_put(request: Request):                                   # type: ignore[no-untyped-def]
        """#25 **混合端点**:``svc``(备份目录与 ACL)+ ``user``(写文件)。白名单只四键(C-32)。"""
        try:
            auth(request, (ROLE_CONSOLE,), action="wsl.config.put")
            body = await svc._json(request)
            d.installer.ensure_backup_dir()                                        # 服务半
            desired = {k: v for k, v in body.items() if k in ("memory", "processors", "autoMemoryReclaim", "swap")
                       and v is not None}
            out = await via_pipe("wsl.config.put", {"desired": desired}, timeout_s=TIMEOUT_S["wsl"], request=request)
        except WaError as e:
            return fail(e, request)
        if out.get("pending_restart"):
            d.alerts.firing(A.WSLCONFIG_PENDING_RESTART, subject="wsl", evidence={"changed": out.get("changed")})
        return out

    # ================================================================== #26 / #27 / #46 / #47 内核与发行版
    @app.post("/wa/v1/wsl/kernel/verify")
    @wa_response()
    async def kernel_verify(request: Request):                                    # type: ignore[no-untyped-def]
        auth(request, (ROLE_CONSOLE, ROLE_INSTALLER), action="wsl.kernel.verify")
        return await d.installer.kernel_verify(trace_id=request.state.trace_id)

    @app.post("/wa/v1/wsl/kernel/rollback")
    @wa_response(accepted)
    async def kernel_rollback(request: Request):                                  # type: ignore[no-untyped-def]
        auth(request, (ROLE_CONSOLE, ROLE_INSTALLER), action="wsl.kernel.rollback")
        body = await svc._json(request)
        return await d.installer.kernel_rollback(confirm_shutdown=bool(body.get("confirm_shutdown")),
                                                trace_id=request.state.trace_id)

    @app.post("/wa/v1/wsl/kernel/apply")
    @wa_response(accepted)
    async def kernel_apply(request: Request):                                     # type: ignore[no-untyped-def]
        """#46:**必须带 ``{confirm_shutdown:true}``**,否则 400(00 §11.6 [NOSHUTDOWN])。"""
        auth(request, (ROLE_CONSOLE, ROLE_INSTALLER), action="wsl.kernel.apply", require_elevation=True)
        body = await svc._json(request)
        return await d.installer.kernel_apply(confirm_shutdown=bool(body.get("confirm_shutdown")),
                                             kernel_src=body.get("kernel_src"),
                                             trace_id=request.state.trace_id)

    @app.post("/wa/v1/wsl/distro/repair")
    @wa_response(accepted)
    async def distro_repair(request: Request):                                    # type: ignore[no-untyped-def]
        auth(request, (ROLE_CONSOLE, ROLE_INSTALLER), action="wsl.distro.repair")
        body = await svc._json(request)
        return await via_pipe("wsl.distro.repair", {"confirm": bool(body.get("confirm"))},
                             timeout_s=TIMEOUT_S["wsl"] * 4, request=request)
