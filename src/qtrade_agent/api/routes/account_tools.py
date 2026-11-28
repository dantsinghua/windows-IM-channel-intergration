from __future__ import annotations
from typing import Any
from urllib.parse import quote
from ..auth import require_account
from ..http import ApiError, Request, Response, _json_or_empty, accepted_job, reject_invalid
from ...events import iso8601
import asyncio
import base64
from .. import routes_ext2 as extension
from ...models import json_safe
from ..routes_ext2 import _account_or_404, _submit_op


def register(app, prefix, agent, cfg, _principal):
    def _runtime_action_guard(request: Request, account_id: str, level: str, channel: str):
        p = _principal(request, level)
        require_account(p, account_id)
        row = agent.accounts.get(account_id)
        if row["channel"] != channel:
            raise ApiError(409, "NOT_APPLICABLE", f"{row['channel']} 通道不支持本操作", reason="not_applicable")
        request.state.account_id = account_id
        return p, row

    @app.post(f"{prefix}/accounts/{{account_id}}/webui/open")
    async def webui_open(request: Request, account_id: str):
        """#97,级别 W:QQ 临时开 NapCat WebUI(C-35);``running`` 态下开需重启容器,响应带 ``restart:true``。"""
        p, row = _runtime_action_guard(request, account_id, "write", "qq")
        body = await _json_or_empty(request)
        # persist：一直开着，直到用户自己关。不写到期时间，到期任务就不会再重启容器。
        until = None
        if not body.get("persist"):
            minutes = int(body.get("minutes") or cfg.runtime.webui_temp_minutes)
            until = agent.clock() + minutes * 60_000
        res = await agent.accounts.set_webui(account_id, True, until_ms=until, actor=p.actor)
        port = row.get("webui_port") or (16300 + int(row["seq"]))
        if not await agent.runtime.wait_napcat_webui(port):
            raise ApiError(503, "NOT_READY", "NapCat 工作台尚未开始应答，请稍后再打开", reason="napcat_webui_unavailable", retryable=True)
        until_ms = res.get("until_ms")
        url = f"http://127.0.0.1:{port}/"
        token = await agent.runtime.napcat_webui_access_token(row)
        if token:
            url += f"webui?token={quote(token)}"
        return {"ok": True, "url": url, "until": iso8601(until_ms) if until_ms else None, **res}

    @app.post(f"{prefix}/accounts/{{account_id}}/webui/close")
    async def webui_close(request: Request, account_id: str):
        """#98,级别 W:关 WebUI + 重启容器;已关 → 200 no-op。"""
        p, _ = _runtime_action_guard(request, account_id, "write", "qq")
        return {"ok": True, **(await agent.accounts.set_webui(account_id, False, actor=p.actor))}

    @app.post(f"{prefix}/accounts/{{account_id}}/export-identity")
    async def export_identity(request: Request, account_id: str):
        """#99,级别 A,**仅 QQ**:打包 ``accounts/<id>/data`` → ``202 {job_id}``;账号须 ``stopped``(卷一致性)否则 409。

        企点数据卷**不提供导出**(设备档案不可迁移)⇒ ``NOT_APPLICABLE``。"""
        p, row = _runtime_action_guard(request, account_id, "admin", "qq")
        if row["state"] != "stopped":
            raise ApiError(409, "NOT_APPLICABLE", f"导出前须先停止账号(当前 {row['state']})", reason="not_stopped")
        job_id = agent.store.job_create(kind="identity_export", actor=p.actor, account_id=account_id)
        agent.spawn_job(job_id, "identity_export", lambda: agent.export_identity_job_body(job_id, account_id))
        return accepted_job(job_id)

    @app.post(f"{prefix}/accounts/{{account_id}}/runtime/reconnect-adb")
    async def reconnect_adb(request: Request, account_id: str):
        """#100,级别 W,**仅企点**:``adb disconnect`` + ``connect``(与 04 H06 自愈同一实现)→ ``{ok, adb_state}``。"""
        p, row = _runtime_action_guard(request, account_id, "write", "qidian")
        return {"ok": True, **(await agent.reconnect_adb(row))}

    @app.post(f"{prefix}/accounts/{{account_id}}/runtime/restart-stream")
    async def restart_stream(request: Request, account_id: str):
        """#101,级别 W,**仅企点**:重建 ``adb forward`` 与 scrcpy-server(04 H07 自愈同一实现)。

        ⚠️ 画面流(#34 WS)本期没有执行体 ⇒ 这里只做 ``adb forward`` 的重建并如实回 ``stream_restarted:false``,
        **不假装重建了 scrcpy**(见 rulings R6-58 (cw))。"""
        p, row = _runtime_action_guard(request, account_id, "write", "qidian")
        return {"ok": True, **(await agent.restart_stream(row))}


def register_screenshot(app, agent, cfg, caps_by_op, P, principal):
    # ================================================================== #33 截图
    @app.get(f"{P}/accounts/{{account_id}}/screenshot")
    async def account_screenshot(request: Request, account_id: str):
        """#33,级别 R:``?region=x,y,w,h&format=png|jpeg`` → **二进制图**;经队列(不插队)。

        🔴 **R6-58 (bb)/(cz)**:适配器契约里 ``data['png']`` 仍是裸 ``bytes``(给本端点与直调方用),
        但**落库与出 JSON 两处一律经 `json_safe`** 换成 ``{__binary__, len}`` 占位;图片本体由本端点直接回流,
        另按 §2.8.2 落 ``media/`` 并把 ``media_id`` / ``sha256`` 放响应头(复盘走那条路)。
        QQ ⇒ ``409 NOT_APPLICABLE``(§3.10 目录 `channels.qq='not_applicable'`)。
        """
        p = principal(request, "read")
        row = _account_or_404(agent, p, account_id)
        fmt = (request.query_params.get("format") or "png").lower()
        reject_invalid(fmt not in ("png", "jpeg"), "/format", "bad_format", "format 须为 png|jpeg")
        region = request.query_params.get("region")
        args: dict[str, Any] = {}
        if region:
            parts = region.split(",")
            reject_invalid(len(parts) != 4 or not all(x.strip().lstrip("-").isdigit() for x in parts),
                           "/region", "bad_region", "region 须为 x,y,w,h 四个整数")
            x, y, w, h = (int(v) for v in parts)
            reject_invalid(w <= 0 or h <= 0, "/region", "bad_region", "region 的 w/h 须为正整数")
            args["region"] = {"x": x, "y": y, "w": w, "h": h}
        if fmt != "png":
            args["format"] = fmt
        if row["channel"] == "qq":
            raise ApiError(409, "NOT_APPLICABLE", "QQ 通道不支持截图(§3.10 目录 channels.qq='not_applicable')",
                           reason="not_applicable")
        res = await _submit_op(agent, cfg, caps_by_op, request, p, account_id, "screenshot", args)
        if not res.ok:
            code = res.code
            status = {"TIMEOUT": 504, "NOT_READY": 503, "TARGET_NOT_FOUND": 404, "INTERNAL": 500}.get(code, 409)
            msg = res.error.message if res.error is not None else f"截图失败:{code}"
            raise ApiError(status, code, msg, reason=(res.error.reason if res.error is not None else "") or "screenshot_failed",
                           extra={"result": json_safe(res.data)})
        data = res.data or {}
        raw = data.get("png") if isinstance(data.get("png"), (bytes, bytearray)) else None
        if raw is None and isinstance(data.get("png_b64"), str):
            try:
                raw = base64.b64decode(data["png_b64"])
            except ValueError:
                raw = None
        if raw is None:
            raise ApiError(503, "NOT_READY", "适配器没有回图片体(data.png / data.png_b64 都为空)",
                           reason="screenshot_no_image", extra={"result": json_safe(data)})
        mime = "image/jpeg" if fmt == "jpeg" else "image/png"
        headers = {"Cache-Control": "no-store", "X-QT-Trace-Id": res.trace_id or ""}
        media = getattr(agent, "media", None)
        if media is not None:
            try:
                out = await asyncio.to_thread(
                    lambda: media.put_bytes(bytes(raw), kind="image",
                                            origin={"kind": "screenshot", "account_id": account_id,
                                                    "trace_id": res.trace_id}))
                if out.get("media_id") is not None:
                    headers["X-QT-Media-Id"] = str(out["media_id"])
                if out.get("sha256"):
                    headers["X-QT-Sha256"] = str(out["sha256"])
            except Exception as e:                  # 落 media 失败不该让截图取不到(复盘少一条,图还在)
                extension.log.warning("#33 截图落 media 失败 account=%s: %s", account_id, e)
        return Response(content=bytes(raw), media_type=mime, headers=headers)
