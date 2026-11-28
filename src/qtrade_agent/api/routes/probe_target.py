from __future__ import annotations
import asyncio
from typing import Any, Optional

from .audit import record_api_audit
from .. import routes_ext as extension
from ...ids import ulid
from ..http import (
    ApiError, JSONResponse, Request, _json_or_empty, invalid_field, read_authorized_json,
    reject_invalid, require_found,
)
from ..routes_ext import _audit, _wa, checked_wa_body

# ================================================================== #75 探测(full / sample 两路)
async def _probe_full(agent, targets: list[str], *, trigger: str, detail: str) -> dict[str, Any]:
    """全量/指定目标探测:Windows 侧转 ``POST /wa/v1/probe``,WSL 侧走可注入的四级探测器。

        WSL 侧没有探测器(缺省)⇒ 该侧每个目标记 ``SKIPPED(agent_probe_disabled)``(04 §3.4 (df) 的开放项,
        **诚实记录,不假装探过**)。WSL 侧的结论经 ``PUT /wa/v1/probes`` 回写(真值只在 winagent.db)。
        """
    run_id = ulid(agent.clock())
    results: list[dict[str, Any]] = []
    try:
        wa_body = await _wa(agent, "POST", "/wa/v1/probe", json_body={"targets": targets or None, "trigger": trigger,
                                                               "detail": detail, "run_id": run_id}, timeout_s=60.0)
        results.extend({**row, "side": row.get("side") or "windows"} for row in (wa_body or {}).get("results") or [])
    except ApiError as e:
        results.append({"side": "windows", "target": None, "status": "SKIPPED", "level_reached": "none",
                        "detail": e.reason or "winagent_error"})
    probe: Optional[extension.LevelProbe] = getattr(agent, "net_probe", None)
    wsl_rows: list[dict[str, Any]] = []
    for t in targets:
        if probe is None:
            wsl_rows.append({"side": "wsl", "target": t, "status": "SKIPPED", "level_reached": "none",
                             "detail": "agent_probe_disabled"})
            continue
        try:
            out = await probe.probe(t, timeout_s=5.0)
        except Exception as e:
            out = {"status": "FAIL", "level_reached": "none", "detail": repr(e)[:200]}
        wsl_rows.append({"side": "wsl", "target": t, "run_id": run_id, **out})
    results += wsl_rows
    if wsl_rows and probe is not None:
        try:
            await _wa(agent, "PUT", "/wa/v1/probes", json_body={"run_id": run_id, "results": wsl_rows})
        except ApiError as e:
            extension.log.warning("#75 WSL 侧结果回写失败(%s):结果照常同步返回,库里没有这一份", e.reason)
    return {"run_id": run_id, "results": results}


def register(app, agent, P, principal, json_or_empty):
    @app.post(f"{P}/system/probe")
    async def system_probe(request: Request):
        """#75,级别 W。``mode`` 缺省 ``"probe"``(= 全量/指定目标四级探测,同步返回 ``{run_id, results}``);
        ``mode:"sample"``(C-1,04 §2.8.4)= 实测采样,返回逐字 ``{sampled_at, duration_s, rows, skipped}`` —— **没有 `run_id`**
        (sample 不产生 `probe_result`)。``mode:"full"`` 是 ``"probe"`` 的同义词(04 §3.4 用这个写法)。
        """
        p, body = await read_authorized_json(request, principal, "write", json_or_empty)
        mode = body.get("mode") or "probe"
        reject_invalid(mode not in ("probe", "full", "sample"), "/mode", "bad_mode", "mode 须为 probe|full|sample")
        if mode == "sample":
            raw = body.get("duration_s", 10)
            try:
                duration = float(raw)
            except (TypeError, ValueError):
                raise invalid_field("/duration_s", "bad_duration", "duration_s 须为数字")
            if not 0 < duration <= extension.PROBE_SAMPLE_MAX_S:
                raise invalid_field("/duration_s", "bad_duration", f"duration_s 须在 (0, {extension.PROBE_SAMPLE_MAX_S}]")
            out = await agent.sample_observed(duration_s=duration)
            running = {r["channel"] for r in agent.store.list_accounts(state="running")}
            skipped = [{"channel": ch, "account_id": None, "reason": "no_running_account"}
                       for ch in ("qidian", "qq", "wechat") if ch not in running]
            _audit(agent, p, "system.probe", detail={"mode": "sample", "duration_s": duration, "rows": len(out.get("rows") or [])})
            return {"ok": True, "sampled_at": out.get("sampled_at"), "duration_s": out.get("duration_s"),
                    "rows": out.get("rows") or [], "skipped": skipped}
        targets = body.get("targets") or []
        reject_invalid(not isinstance(targets, list) or any(not isinstance(t, str) or not t for t in targets),
                       "/targets", "bad_targets", "targets 须为非空字符串数组(缺省 = 全量)")
        trigger = body.get("trigger") or "manual"
        reject_invalid(trigger not in ("manual", "wizard", "install"),
                       "/trigger", "bad_trigger", "trigger 须为 manual|wizard|install")
        out = await _probe_full(agent, list(targets), trigger=trigger, detail=str(body.get("detail") or ""))
        _audit(agent, p, "system.probe", detail={"mode": mode, "trigger": trigger, "targets": targets, "run_id": out["run_id"]})
        return {"ok": True, **out}


def register_results(app, prefix, agent, _principal):
    # ------------------------------------------------------------------ #76b / #79 探测采样与自检(console 交接的两条端点冲突)
    @app.get(f"{prefix}/system/probes")
    async def system_probes(request: Request, kind: str = "result", run_id: Optional[str] = None):
        """#76:``?kind=result`` 读 ``probe_results``(转 WinAgent ``GET /wa/v1/probes``);
        ``?kind=observed`` 读 ``probe_targets_observed``(C-1 实测采样)。

        🔴 **采样行的稳定 id = `id` 列**(02 §3.2 `probe_targets_observed` DDL 的 `INTEGER PRIMARY KEY`):
        #76b 的 `observed_ids` 就是它,控制台不得用「行下标」顶(见 rulings R6-58 (bq))。
        """
        _principal(request, "read")
        reject_invalid(kind not in ("result", "observed"), "/kind", "bad_kind", "kind 须为 result|observed")
        if kind == "observed":
            # 🔴 `probe_targets_observed` 在 **winagent.db**、Agent 够不着 ⇒ 只能转发。
            # WinAgent 侧补上 `GET /wa/v1/probes?kind=observed`(rulings (ci))就自然走通;
            # 还没补时它回 404 ⇒ **诚实报上游缺口**(503 + 明确 reason),不假装有数据。
            body = await _wa_probes("GET", "/wa/v1/probes?kind=observed", missing_reason="wa_observed_endpoint_missing",
                                    missing_hint="需补 GET /wa/v1/probes?kind=observed") or {}
            # `targets` = 正式探测目标(`settings['probe.targets']`,元素 "host:port",裁决 A-16);
            # 行上的 `in_config` 由 WinAgent 派生 —— 04 §2.8.4 的面板靠它默认只勾新增项。
            return {"ok": True, "kind": "observed", "data": body.get("observed") or [], "targets": body.get("targets") or []}
        body = await _wa_probes("GET", "/wa/v1/probes" + (f"?run_id={run_id}" if run_id else "?latest=1"))
        return {"ok": True, "kind": "result", "data": (body or {}).get("results") or []}

    async def _wa_probes(method: str, path: str, *, json_body: Optional[dict[str, Any]] = None,
                         missing_reason: Optional[str] = None, missing_hint: str = "") -> Optional[dict[str, Any]]:
        """转发到 WinAgent 的探测端点;**404 与「不可达 / 其它错」分成两个 reason**,现场一眼能分清是
        「上游还没这个端点」还是「上游挂了」。"""
        try:
            res = await agent.winagent.request(method, path, json=json_body, timeout_s=3.0, retry=(method == "GET"))
        except Exception as e:
            raise ApiError(503, "NOT_READY", f"WinAgent 不可达:{e}", reason="winagent_offline", retryable=True)
        status, body = res
        return checked_wa_body(status, body, missing_reason, missing_hint, strict_ok=True)

    @app.put(f"{prefix}/settings/probe")
    async def adopt_probe_targets(request: Request):
        """#76b,级别 A:``{observed_ids:[…]}`` → 写选中行 ``adopted_ms`` 并更新 ``probe.targets``,回 ``{adopted, targets}``。

        🔴 **入参形态以 02 #76b 为准**(端点 owner 是 02):给的是**采样行 id**,不是 01 §2.7.9 写的 `{targets:[…]}`。
        传 `targets` 一律 400 并指明改用 `observed_ids`,免得前端按 01 写完才在真机上发现对不上。
        """
        p, body = await read_authorized_json(request, _principal, "admin", _json_or_empty)
        reject_invalid("targets" in body and "observed_ids" not in body,
                       "/observed_ids", "use_observed_ids", "本端点收的是采样行 id:{observed_ids:[…]}(02 #76b),不是 {targets:[…]}")
        ids = body.get("observed_ids")
        # 🔴 裁决 A-14(04 §2.8.4「替换整表不追加,让用户能删旧项」):`observed_ids` 是**采纳后的全集**,
        #    不在里面的已采纳行会被取消采纳;**`[]` 是合法入参 = 清空正式目标表**,不能当「缺参」挡掉。
        reject_invalid(not isinstance(ids, list) or any(not isinstance(x, int) or isinstance(x, bool) for x in ids),
                       "/observed_ids", "bad_observed_ids", "observed_ids 须为整数数组(采纳后的全集;[] = 清空)")
        reject_invalid(len(set(ids)) != len(ids), "/observed_ids", "duplicate_ids", "observed_ids 有重复")
        body = await _wa_probes("PUT", "/wa/v1/probes/adopt", json_body={"observed_ids": ids},
                                missing_reason="wa_adopt_endpoint_missing",
                                missing_hint="需补 PUT /wa/v1/probes/adopt 写 adopted_ms 与 probe.targets")
        record_api_audit(agent, p, "settings.update", {"group": "probe", "observed_ids": ids})
        body = body or {}
        return {"ok": True, "adopted": body.get("adopted") or [], "targets": body.get("targets") or [],
                "hosts_by_channel": body.get("hosts_by_channel") or {}, "adopted_rows": body.get("adopted_rows") or []}

    @app.get(f"{prefix}/system/selftest")
    async def system_selftest_latest(request: Request, run_id: Optional[str] = None):
        """01 §2.7.9 要的「页面直开就能看上次结果」:不带 ``run_id`` = **最近一轮**;带则等价于 #79。

        02 只有 ``#79 GET /system/selftest/{run_id}``,没有「最近一轮」入口(见 rulings R6-58 (br));
        本端点是**补的兄弟端点**,#79 原样保留。没跑过 ⇒ ``{ok:true, data:null}``(不是 404,页面要能显示「暂无」)。
        """
        _principal(request, "read")
        rid = run_id or agent.store.settings_get("system.selftest.last")
        return {"ok": True, "run_id": rid, "data": agent.store.settings_get(f"system.selftest.{rid}") if rid else None}

    @app.get(f"{prefix}/system/selftest/{{run_id}}")
    async def system_selftest_run(request: Request, run_id: str):
        """#79:按 ``run_id`` 读自检结果;不存在 404。"""
        _principal(request, "read")
        data = require_found(agent.store.settings_get(f"system.selftest.{run_id}"), "自检轮次不存在:", run_id)
        return {"ok": True, "run_id": run_id, "data": data}


def register_selftest(app, agent, P, principal, json_or_empty):
    # ================================================================== #78 自检
    async def _observe_account_containers() -> dict[str, Any]:
        """把已经 inspect 过的 QQ / 企点容器收成自检字段。不启动、不删除容器。"""
        rows = agent.store.list_accounts()
        runtime = getattr(agent, "runtime", None)
        containers = []
        qq_by_state = {True: [], False: [], None: []}
        for row in rows:
            if (row.get("channel") not in ("qq", "qidian") or
                    row.get("state") not in ("running", "degraded", "starting", "logging_in")):
                continue
            try:
                running = bool((await runtime.inspect(row)).running) if runtime is not None else None
            except Exception:
                running = None
            aid, channel = row["id"], row["channel"]
            containers.append({"id": aid, "channel": channel, "running": running is True})
            if channel == "qq":
                qq_by_state[running].append(aid)
        skipped = []
        if qq_by_state[True]:
            ok, detail = True, "、".join(qq_by_state[True]) + " 运行中"
        elif qq_by_state[False] and not qq_by_state[None]:
            ok, detail = False, "、".join(qq_by_state[False]) + " 未在运行"
        else:
            ok, detail = None, ""
            skipped.append({"step": "napcat", "reason": "no_executor" if qq_by_state[None] or not containers else "no_qq"})
        return {"napcat_ok": ok, "napcat_detail": detail, "account_containers": containers, "skipped": skipped}

    @app.post(f"{P}/system/selftest")
    async def system_selftest_run(request: Request):
        """#78,级别 A → ``202 {run_id}``;结果经 #79 ``GET /system/selftest/{run_id}`` 取(02 逐字给的就是 `run_id`,
        **不是 `job_id`** —— `jobs.kind` 的 CHECK 里没有 selftest,硬塞会直接违反约束)。

        一次性安装容器 ``qtrade-selftest``（adb 16099）只在安装向导里启动、测完即删。
        日常自检不启动它，也不把它写进检查结果。已有 QQ / 企点容器时，NapCat 与账号容器按 ``inspect`` 的真实结果填写；
        没有任何可检查的账号容器时，``napcat_ok`` 回 ``null`` 并登记跳过原因。
        日常接口不执行临时 redroid 启动检查，始终登记 ``redroid_boot/no_executor``，不编造启动耗时。
        """
        p, body = await read_authorized_json(request, principal, "admin", json_or_empty)
        run_id = ulid(agent.clock())
        targets = body.get("targets") or []
        reject_invalid(not isinstance(targets, list), "/targets", "bad_targets", "targets 须为数组")

        async def body_fn() -> None:
            started = agent.clock()
            try:
                ping = await agent.winagent.ping()
            except Exception:
                ping = None
            try:
                probes = (await _probe_full(agent, list(targets), trigger="install", detail="selftest"))["results"]
            except ApiError as e:
                probes = [{"side": "windows", "status": "SKIPPED", "level_reached": "none", "detail": e.reason or "probe_failed"}]
            runtime_view = await _observe_account_containers()
            skipped = runtime_view.pop("skipped")
            data = {"run_id": run_id, "redroid_boot_ms": None, **runtime_view,
                    "winagent_ok": ping is not None, "winagent_version": (ping or {}).get("version"),
                    "probes": probes, "started_at": extension._iso(started), "finished_at": extension._iso(agent.clock()),
                    "skipped": skipped + [{"step": "redroid_boot", "reason": "no_executor"}]}
            agent.store.settings_set(f"system.selftest.{run_id}", data, actor=p.actor)
            agent.store.settings_set("system.selftest.last", run_id, actor=p.actor)
            agent.events.emit("job", payload={"job_id": run_id, "kind": "selftest", "state": "succeeded"})

        asyncio.create_task(body_fn(), name=f"selftest:{run_id}")
        _audit(agent, p, "system.selftest", detail={"run_id": run_id})
        return JSONResponse(status_code=202, content={"ok": True, "run_id": run_id})
