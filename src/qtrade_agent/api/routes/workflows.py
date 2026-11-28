from __future__ import annotations
from typing import Any

from .. import app as api
from ...workflow import WorkflowParseError
from ..http import (
    ApiError, JSONResponse, Request, _json_or_empty, read_authorized_json, reject_invalid,
    require_found,
)
from ..serialize import workflow_run_view, workflow_step_view, workflow_view


def register(app, prefix, agent, _principal):
    # ------------------------------------------------------------------ #38~#47 工作流(02 §3.4.3)
    def _wf_or_404(workflow_id: str) -> dict[str, Any]:
        return require_found(agent.workflows.get(workflow_id), "工作流不存在:", workflow_id)

    def _wf_parse_error(e: WorkflowParseError) -> ApiError:
        """#39/#41/#47:解析校验失败 ``400`` **带行号**(``errors:[{line, message}]``)。"""
        return ApiError(400, "INVALID_ARGS", "工作流 YAML 校验未过", reason="workflow_invalid", extra={"errors": e.as_list()})

    def save_workflow(body, actor, current=None):
        reject_invalid(not isinstance(body.get("yaml"), str), "/yaml", "bad_yaml", "yaml 必填")
        try:
            name = body["name"].strip() if current is None else str(body.get("name") or current["name"])
            defaults = current or {}
            wf = agent.workflows.upsert(name=name, yaml=body["yaml"], enabled=bool(body.get("enabled", defaults.get("enabled", True))),
                                        schedule_cron=body.get("schedule_cron", defaults.get("schedule_cron")), actor=actor)
        except WorkflowParseError as e:
            raise _wf_parse_error(e)
        return {"ok": True, "data": workflow_view(wf)}

    @app.get(f"{prefix}/workflows")
    async def list_workflows(request: Request):
        """#38:列表**不含 yaml 全文**(G-09:工作流只存表)。"""
        _principal(request, "read")
        return {"ok": True, "data": [workflow_view(w, with_yaml=False) for w in agent.workflows.list()]}

    @app.post(f"{prefix}/workflows", status_code=201)
    async def create_workflow(request: Request):
        """#39,级别 A:``{name, yaml, enabled?, schedule_cron?}``。"""
        p, body = await read_authorized_json(request, _principal, "admin")
        reject_invalid(not isinstance(body.get("name"), str) or not body["name"].strip(),
                       "/name", "bad_name", "name 必填")
        return save_workflow(body, p.actor)

    @app.get(f"{prefix}/workflows/{{workflow_id}}")
    async def get_workflow(request: Request, workflow_id: str):
        """#40:含 yaml。"""
        _principal(request, "read")
        return {"ok": True, "data": workflow_view(_wf_or_404(workflow_id))}

    @app.put(f"{prefix}/workflows/{{workflow_id}}")
    async def put_workflow(request: Request, workflow_id: str):
        """#41,级别 A:整体替换,``version+1``。"""
        p = _principal(request, "admin")
        cur = _wf_or_404(workflow_id)
        body = await request.json()
        return save_workflow(body, p.actor, cur)

    @app.delete(f"{prefix}/workflows/{{workflow_id}}")
    async def delete_workflow(request: Request, workflow_id: str):
        """#42,级别 A:有**运行中** run → ``409``(终态 run 连同 steps 同事务一并删,否则 FK 让定义永远删不掉)。"""
        p = _principal(request, "admin")
        _wf_or_404(workflow_id)
        try:
            agent.workflows.delete(workflow_id, actor=p.actor)
        except RuntimeError as e:
            if "workflow_has_active_runs" in str(e):
                raise ApiError(409, "RESOURCE_EXHAUSTED", "该工作流仍有运行中的 run", reason="workflow_has_active_runs")
            raise
        return {"ok": True, "deleted": True, "id": workflow_id}

    @app.post(f"{prefix}/workflows/{{workflow_id}}/run")
    async def run_workflow(request: Request, workflow_id: str):
        """#43,级别 W:``{args, idempotency_key?}`` → ``202 {run_id}``;事件 ``workflow{status:'started'}``。"""
        p = _principal(request, "write")
        _wf_or_404(workflow_id)
        body = await _json_or_empty(request)
        run_id = await agent.workflows.run(workflow_id, body.get("args") or {}, trigger="api", actor=p.actor)
        return JSONResponse(status_code=202, content={"ok": True, "run_id": run_id})

    api.register_list_workflow_runs(app, _principal, agent, _wf_or_404)

    @app.get(f"{prefix}/workflows/runs/{{run_id}}")
    async def get_workflow_run(request: Request, run_id: str):
        """#45:``{run, steps:[…]}``,每步留痕。"""
        _principal(request, "read")
        st = agent.workflows.status(run_id)
        require_found(st.get("run"), "工作流运行不存在:", run_id)
        return {"ok": True, "run": workflow_run_view(st["run"]), "steps": [workflow_step_view(x) for x in st["steps"]]}

    @app.post(f"{prefix}/workflows/runs/{{run_id}}/cancel")
    async def cancel_workflow_run(request: Request, run_id: str):
        """#46(取消半)。"""
        _principal(request, "write")
        require_found(agent.workflows.status(run_id).get("run"), "工作流运行不存在:", run_id)
        return {"ok": True, "cancelled": bool(agent.workflows.cancel(run_id))}

    @app.post(f"{prefix}/workflows/runs/{{run_id}}/resume")
    async def resume_workflow_run(request: Request, run_id: str):
        """#46(续跑半):从 ``paused`` 由人续跑。"""
        p = _principal(request, "write")
        require_found(agent.workflows.status(run_id).get("run"), "工作流运行不存在:", run_id)
        return {"ok": True, "resumed": bool(await agent.workflows.resume(run_id, actor=p.actor))}

    @app.post(f"{prefix}/workflows/validate")
    async def validate_workflow(request: Request):
        """#47,级别 R:``{yaml}`` → ``{ok, errors:[{line,message}]}``(控制台编辑器用)。"""
        _, body = await read_authorized_json(request, _principal, "read")
        reject_invalid(not isinstance(body.get("yaml"), str), "/yaml", "bad_yaml", "yaml 必填")
        from ...workflow import validate as wf_validate
        return wf_validate(body["yaml"])
