from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from .. import svc
from ..errors import FORBIDDEN, INVALID_ARGS, TARGET_NOT_FOUND, WaError
from ..svc import ACTOR_AGENT, ACTOR_BY_ROLE, ROLE_AGENT, ROLE_CONSOLE, ROLE_INSTALLER, authorized, fail
from ..vault import entry_name, is_reserved_entry


def register(app: FastAPI, d: svc.SvcDeps, auth) -> None:
    reserved = (d.cfg.api.agent_token_ref, d.cfg.api.console_token_ref)

    def refuse_reserved(name: str, request: Request, role: str, action: str) -> None:
        """05 §2.2.2:``winagent`` 类令牌条目经 HTTP 只许安装器写;Agent/控制台读、写、删、flag 一律 403。"""
        if not is_reserved_entry(name, reserved):
            return
        d.audit.record(actor=ACTOR_BY_ROLE[role], action=action, target=entry_name(name), result=FORBIDDEN,
                       ip=svc._client_host(request), trace_id=request.state.trace_id)
        raise WaError(FORBIDDEN, "WinAgent 自身令牌条目不经 HTTP 读写", reason="reserved_entry")

    # ================================================================== #7~#12 vault
    @app.get("/wa/v1/vault")
    @authorized(auth, (ROLE_AGENT, ROLE_CONSOLE), action="vault.list")
    async def vault_list(request: Request, scope: Optional[str] = None):          # type: ignore[no-untyped-def]
        return {"items": d.vault.list(scope=scope)}

    @app.post("/wa/v1/vault/{name:path}/read")
    async def vault_read(name: str, request: Request):                            # type: ignore[no-untyped-def]
        """#11:**仅 Agent 令牌**;控制台 → 403;只接受 loopback / WSL 子网来源;**须带 ``X-Trace-Id``**(C-06)。"""
        try:
            role = auth(request, (ROLE_AGENT,), action="vault.read", target=name)
            refuse_reserved(name, request, role, "vault.read")
            if not request.headers.get("X-Trace-Id"):
                raise WaError(INVALID_ARGS, "读密钥必须带 X-Trace-Id(读有副作用,要能追溯)", reason="missing_trace_id")
            if not svc._is_local_or_wsl(svc._client_host(request), d.netprobe.state.wsl_subnet):
                raise WaError(FORBIDDEN, "读密钥只接受 loopback 或 WSL 子网来源", reason="source_not_allowed")
            value = await d.vault.read(name, trace_id=request.headers["X-Trace-Id"], owner=ACTOR_AGENT)
        except WaError as e:
            return fail(e, request)
        if value is None:
            return JSONResponse({"ok": False, "code": TARGET_NOT_FOUND}, status_code=404)
        return {"value": value}

    @app.post("/wa/v1/vault/{name:path}/flag")
    async def vault_flag(name: str, request: Request):                            # type: ignore[no-untyped-def]
        try:
            role = auth(request, (ROLE_AGENT,), action="vault.flag", target=name)
            refuse_reserved(name, request, role, "vault.flag")
            body = await svc._json(request)
        except WaError as e:
            return fail(e, request)
        d.vault.flag(name, suspect=bool(body.get("suspect", True)), owner=ACTOR_BY_ROLE[role],
                     trace_id=request.state.trace_id)
        return Response(status_code=204)

    @app.head("/wa/v1/vault/{name:path}")
    async def vault_head(name: str, request: Request):                            # type: ignore[no-untyped-def]
        try:
            auth(request, (ROLE_AGENT, ROLE_CONSOLE), action="vault.head", target=name)
        except WaError as e:
            return Response(status_code=e.http_status)
        return Response(status_code=200 if d.vault.exists(name) else 404)

    @app.put("/wa/v1/vault/{name:path}")
    async def vault_put(name: str, request: Request):                             # type: ignore[no-untyped-def]
        """#9:``{value, scope}``;**请求体不进日志、响应不回显值**。"""
        try:
            role = auth(request, (ROLE_AGENT, ROLE_CONSOLE, ROLE_INSTALLER), action="vault.write", target=name)
            if role != ROLE_INSTALLER:
                refuse_reserved(name, request, role, "vault.write")
            body = await svc._json(request)
            if "value" not in body:
                raise WaError(INVALID_ARGS, "缺少 value", reason="missing_value")
            await d.vault.put(name, str(body["value"]), scope=str(body.get("scope") or "other"),
                              owner=ACTOR_BY_ROLE[role], trace_id=request.state.trace_id)
        except WaError as e:
            return fail(e, request)
        return Response(status_code=204)

    @app.delete("/wa/v1/vault/{name:path}")
    async def vault_delete(name: str, request: Request):                          # type: ignore[no-untyped-def]
        try:
            role = auth(request, (ROLE_AGENT, ROLE_CONSOLE), action="vault.delete", target=name)
            refuse_reserved(name, request, role, "vault.delete")
        except WaError as e:
            return fail(e, request)
        d.vault.delete(name, owner=ACTOR_BY_ROLE[role], trace_id=request.state.trace_id)
        return Response(status_code=204)
