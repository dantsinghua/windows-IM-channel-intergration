from __future__ import annotations
import asyncio
from typing import Any

from .. import app as api, routes_ext as extension
from ...ids import ulid
from ...models import Command, CommandOrigin
from ..auth import Principal, require_account, require_level, require_operation
from ..http import ApiError, JSONResponse, Request, invalid_field, read_authorized_json, reject_invalid
from ..routes_ext import _audit
from ..routes_ext2 import _account_or_404, note_broadcast
from ..serialize import command_view, result_view, stored_result_view

QIDIAN_SEND_WAIT_MS = 60_000

def command_capability(capabilities, op):
    if not isinstance(op, str) or op not in capabilities:
        raise invalid_field("/op", "unknown_op", f"未知能力 op={op!r}")
    return capabilities[op]


def require_command_level(principal, capability):
    kind = capability["kind"]
    require_level(principal, kind if kind in ("read", "admin") else "write")


def request_origin(request, principal):
    return CommandOrigin(transport=principal.transport, actor=principal.actor, ip=request.client.host if request.client else None)


def new_command(agent, account_id, op, args, key, confirm, timeout_ms, origin):
    return Command(account_id=account_id, op=op, args=args, idempotency_key=key, confirm=confirm,
                   timeout_ms=timeout_ms, origin=origin, trace_id=ulid(), submitted_at_ms=agent.clock())


def check_confirmation(account, confirm):
    reject_invalid(account["channel"] == "wechat" and not confirm,
                   "/confirm", "wechat_confirm_required", "微信不支持 confirm:false(C-30)")


def register(app, prefix, agent, cfg, caps_by_op, _principal, _principal_async):
    # ------------------------------------------------------------------ commands / send
    async def _submit(request: Request, p: Principal, account_id: str, body: dict[str, Any], *, force_confirm: bool = False):
        op = body.get("op")
        args = body.get("args") or {}
        cap = command_capability(caps_by_op, op)
        require_operation(p, op, danger=bool(cap.get("danger")))
        key = body.get("idempotency_key")
        reject_invalid(cap["kind"] != "read" and not key,
                       "/idempotency_key", "idempotency_key_required", "写类指令必带 idempotency_key")
        reject_invalid(key is not None and (not isinstance(key, str) or len(key) > 128),
                       "/idempotency_key", "idempotency_key_invalid", "idempotency_key 须为 ≤128 字符的字符串")
        require_command_level(p, cap)
        acct = _account_or_404(agent, p, account_id)
        confirm = True if force_confirm else bool(body.get("confirm", True))
        check_confirmation(acct, confirm)
        timeout_ms = int(body.get("timeout_ms") or cfg.bus.default_timeout_ms)
        cmd = new_command(agent, account_id, op, args, key, confirm, timeout_ms, request_origin(request, p))
        if acct["channel"] == "qidian" and op.startswith("send_"):
            cmd.result_wait_ms = QIDIAN_SEND_WAIT_MS
            if body.get("timeout_ms"):
                cmd.result_wait_ms = min(QIDIAN_SEND_WAIT_MS, timeout_ms + cfg.confirm_timeout_ms("qidian"))
        request.state.account_id = account_id
        request.state.trace_id = cmd.trace_id
        # §3.5 末行:公网入站(HMAC)**默认 async:true**,结果走 webhook;显式 async:false 才同步等
        want_async = body.get("async")
        if want_async or (want_async is None and getattr(request.state, "hmac", None) is not None):
            from ...bus.validate import validate_args
            invalid = validate_args(op, args)
            if invalid is not None:
                raise ApiError(400, "INVALID_ARGS", invalid.message, reason=invalid.reason)
            task = asyncio.create_task(agent.bus.submit(cmd), name=f"api-async:{cmd.trace_id}")
            async def wait_for_acceptance():
                while agent.store.get_command(cmd.trace_id) is None and not task.done():
                    await asyncio.sleep(0.001)
            try:
                await asyncio.wait_for(wait_for_acceptance(), timeout=cfg.api.http_sync_max_wait_ms / 1000)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise ApiError(503, "NOT_READY", "Command admission did not complete", reason="admission_timeout")
            if agent.store.get_command(cmd.trace_id) is not None:
                # Bus owns admitted jobs; consume unexpected task errors without losing the durable trace.
                def consume_error(t):
                    if not t.cancelled():
                        t.exception()
                task.add_done_callback(consume_error)
                return JSONResponse(status_code=202, content={"ok": True, "trace_id": cmd.trace_id, "accepted": True})
            res = await task
        else:
            task = asyncio.ensure_future(agent.bus.submit(cmd))
            try:
                res = await asyncio.wait_for(asyncio.shield(task), timeout=cfg.api.http_sync_max_wait_ms / 1000)
            except asyncio.TimeoutError:
                return JSONResponse(status_code=202, content={"ok": True, "trace_id": cmd.trace_id, "accepted": True, "pending": True})
        return JSONResponse(status_code=api.HTTP_BY_CODE.get(res.code, 200), content=result_view(res))

    @app.post(f"{prefix}/accounts/{{account_id}}/commands")
    async def post_command(request: Request, account_id: str):
        p = await _principal_async(request, "read")
        return await _submit(request, p, account_id, await request.json())

    @app.post(f"{prefix}/accounts/{{account_id}}/send")
    async def post_send(request: Request, account_id: str):
        p = await _principal_async(request, "write")
        body = await request.json()
        args = {k: body[k] for k in ("session", "text", "image_ref", "file_ref") if k in body}
        op = "send_text" if "text" in args else ("send_image" if "image_ref" in args else "send_file")
        return await _submit(request, p, account_id, {"op": op, "args": args, "idempotency_key": body.get("idempotency_key"),
                                                     "timeout_ms": body.get("timeout_ms"), "async": body.get("async")}, force_confirm=True)

    api.register_list_commands(app, _principal, agent)

    @app.get(f"{prefix}/accounts/{{account_id}}/commands/{{trace_id}}")
    async def get_command(request: Request, account_id: str, trace_id: str):
        p = _principal(request, "read")
        require_account(p, account_id)
        c = agent.store.get_command(trace_id)
        if c is None or c["account_id"] != account_id:
            raise ApiError(404, "TARGET_NOT_FOUND", f"指令不存在:{trace_id}")
        r = agent.store.get_command_result(trace_id)
        return {"ok": True, "command": command_view(c), "result": stored_result_view(r) if r else None}


def register_broadcast(app, agent, cfg, caps_by_op, P, principal, json_or_empty):
    # ================================================================== #36 群发指令
    @app.post(f"{P}/broadcast/commands")
    async def broadcast_commands(request: Request):
        """#36,级别 W:``{account_ids:[…], op, args, idempotency_key, confirm}`` → ``200 {broadcast_id, results:{account_id: CommandResult}}``。

        🔴 **不接受 `"*"`**(02 #36 逐字):群发必须由调用方把账号逐个列出来,免得配置一变就多发给了不该发的人。
        每账号幂等键 = ``key + ':' + account_id``;各账号**并行**提交、各自超时;GATE 与审计照常
        (都在 ``bus.submit`` 里,本端点不绕过)。
        """
        p, body = await read_authorized_json(request, principal, "write", json_or_empty)
        ids = body.get("account_ids")
        reject_invalid(not isinstance(ids, list) or not ids or any(not isinstance(x, str) or not x for x in ids),
                       "/account_ids", "bad_account_ids", "account_ids 须为非空字符串数组")
        reject_invalid("*" in ids, "/account_ids", "wildcard_not_allowed", "群发不接受 '*',须显式列出账号(02 #36)")
        reject_invalid(len(set(ids)) != len(ids), "/account_ids", "duplicate_account_ids", "account_ids 有重复")
        op = body.get("op")
        cap = command_capability(caps_by_op, op)
        key = body.get("idempotency_key")
        reject_invalid(cap["kind"] != "read" and (not isinstance(key, str) or not key or len(key) > 96),
                       "/idempotency_key", "idempotency_key_required", "写类群发必带 idempotency_key(≤96 字符,逐账号再拼 ':<account_id>')")
        require_command_level(p, cap)
        confirm = bool(body.get("confirm", True))
        args = body.get("args") or {}
        for aid in ids:
            check_confirmation(_account_or_404(agent, p, aid), confirm)
        broadcast_id = ulid(agent.clock())
        timeout_ms = int(body.get("timeout_ms") or cfg.bus.default_timeout_ms)
        origin = request_origin(request, p)
        cmds = [new_command(agent, aid, op, args, f"{key}:{aid}" if key else None, confirm, timeout_ms, origin) for aid in ids]
        done = await asyncio.gather(*(agent.bus.submit(c) for c in cmds), return_exceptions=True)
        results: dict[str, Any] = {}
        for aid, res in zip(ids, done):
            if isinstance(res, BaseException):
                extension.log.exception("#36 群发 %s 失败:%s", aid, res)
                results[aid] = {"ok": False, "code": "INTERNAL", "data": {}, "cost_ms": None, "trace_id": None,
                                "source": None, "state_before": None, "state_after": None,
                                "error": {"message": str(res), "reason": "internal", "retryable": True,
                                          "needs_human": False, "details": []}}
            else:
                results[aid] = result_view(res)
        _audit(agent, p, "broadcast.commands", detail={"broadcast_id": broadcast_id, "op": op, "accounts": ids})
        # #37 `GET /broadcast/{broadcast_id}` 要能查回这一次的汇总 ⇒ 落 `settings['broadcast.<id>']`
        # (`jobs.kind` 的 CHECK 里没有 broadcast,硬塞会违反约束;同 #78 自检落 settings 的做法)
        note_broadcast(agent.store, broadcast_id=broadcast_id, op=op, actor=p.actor, results=results,
                       now_ms=agent.clock())
        return {"ok": True, "broadcast_id": broadcast_id, "results": results}


def register_result(app, agent, P, principal):
    # ================================================================== #37 广播作业查询
    @app.get(f"{P}/broadcast/{{broadcast_id}}")
    async def get_broadcast(request: Request, broadcast_id: str):
        """#37,级别 R:一次 #36 群发的汇总。

        落点 = ``settings['broadcast.<broadcast_id>']``(与上一批 #78 自检落 settings 同一做法:
        ``jobs.kind`` 的 CHECK 里没有 broadcast,硬塞会直接违反约束)。**只看得到自己有权的账号**。
        """
        p = principal(request, "read")
        blob = agent.store.settings_get(f"broadcast.{broadcast_id}")
        if not isinstance(blob, dict):
            raise ApiError(404, "TARGET_NOT_FOUND", f"广播不存在:{broadcast_id}")
        results = {aid: r for aid, r in (blob.get("results") or {}).items() if p.allows_account(aid)}
        counts = {"total": len(results), "ok": sum(1 for r in results.values() if r.get("ok"))}
        counts["failed"] = counts["total"] - counts["ok"]
        return {"ok": True, "broadcast_id": broadcast_id, "op": blob.get("op"), "actor": blob.get("actor"),
                "submitted_at": blob.get("submitted_at"), "counts": counts, "results": results}
