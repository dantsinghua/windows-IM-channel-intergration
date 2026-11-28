from __future__ import annotations
import asyncio
import json
import struct
from typing import Any, Optional

from .. import routes_ext2 as extension
from ...ids import ulid
from ...models import json_safe
from ...screen_adb import InputRejected
from ..auth import Principal, principal_from_row
from ..http import (
    ApiError, Request, WebSocket, WebSocketDisconnect, close_socket, invalid_field,
    read_authorized_json, reject_invalid, websocket_bearer,
)
from ..routes_ext2 import _account_or_404, _audit


def register(app, agent, P, principal, json_or_empty):
    # ================================================================== #34 / #35 画面流
    #: 同一账号只允许 1 个 `focus*` 连接(02 #34「后来者 409」);`thumb*` 不限
    focus_holders: dict[str, str] = {}

    @app.websocket(f"{P}/accounts/{{account_id}}/stream")
    async def account_stream(ws: WebSocket, account_id: str):
        """#34,级别 R(WS 升级,子协议 ``qtrade-scrcpy-v1``);注入类控制帧 ``touch/key/scroll/text`` 须 W(R6-72)。

        首帧由服务端发 JSON ``{codec,width,height,profile,fps,seq0}``;此后二进制帧 =
        **8 字节 PTS(毫秒,big-endian uint64)+ Annex-B NAL**;控制帧由客户端发 JSON。

        🔴 执行体没装配 ⇒ 鉴权与参数校验照做,到真要出帧时 ``close(4503, stream_backend_missing)``,
        **一帧都不伪造**;``open`` 失败(拉不起 scrcpy-server)同样 4503。
        """
        p = _ws_principal(agent, ws)
        if p is None:
            return await _ws_close(ws, extension.WS_CLOSE_UNAUTHORIZED, "缺少或无效的令牌")
        if not p.can("read") or not p.allows_account(account_id):
            return await _ws_close(ws, extension.WS_CLOSE_UNAUTHORIZED, "当前令牌无权访问该账号")
        profile = ws.query_params.get("profile") or "thumb"
        if profile not in extension.STREAM_PROFILES:
            return await _ws_close(ws, extension.WS_CLOSE_BAD_FRAME, f"profile 须为 {'|'.join(extension.STREAM_PROFILES)}")
        row = agent.store.get_account(account_id)
        if row is None or row.get("deleted_ms"):
            return await _ws_close(ws, extension.WS_CLOSE_BAD_FRAME, f"账号不存在:{account_id}")
        if row["channel"] != "qidian":
            # 02 #34:QQ 拒绝;微信 NOT_APPLICABLE(用 #33 截图轮询)
            return await _ws_close(ws, extension.WS_CLOSE_NOT_APPLICABLE, f"{row['channel']} 通道不提供画面流")
        is_focus = profile.startswith("focus")
        from ...adapters.qidian.writers import DeviceWriters, InputSession, WriterChanged, drain
        input_owner = InputSession()
        identity = getattr(agent.store, "native_identity", lambda _: {})
        stream_identity = identity(account_id)
        conn_id = ulid(agent.clock())
        if is_focus and focus_holders.get(account_id):
            return await _ws_close(ws, extension.WS_CLOSE_CONFLICT, "该账号已有 focus 连接(同时只允许 1 个)")
        backend: Optional[extension.StreamBackend] = getattr(agent, "stream_backend", None)
        if backend is None:
            return await _ws_close(ws, extension.WS_CLOSE_NOT_READY, "stream_backend_missing:画面流执行体本期未装配")
        try:
            session = await backend.open(account_id, profile=profile)
        except Exception as e:
            extension.log.warning("#34 打开画面流失败 account=%s: %r", account_id, e)
            return await _ws_close(ws, extension.WS_CLOSE_NOT_READY, f"画面流打开失败:{e}")
        if is_focus:
            focus_holders[account_id] = conn_id
        await ws.accept(subprotocol=extension.STREAM_SUBPROTOCOL)
        _audit(agent, p, "stream.open", account_id=account_id, detail={"profile": profile, "conn_id": conn_id})
        meta = dict(getattr(session, "meta", None) or {})
        meta.setdefault("profile", profile)
        pump: Optional[asyncio.Task] = None
        async def release_session():
            if is_focus and focus_holders.get(account_id) == conn_id:
                focus_holders.pop(account_id, None)
            try:
                await session.close()
            except Exception:
                pass

        try:
            await ws.send_json(meta)                      # 首帧 = 服务端发的 JSON(02 #34 逐字)

            async def pump_frames() -> None:
                async for item in session.frames():
                    if isinstance(item, dict):
                        # 执行体下发的 JSON(换档后的新 meta / 02 #101「已连 WS 收到 {type:'restart'} 后重连」)。
                        # restart 先让出 focus 位,客户端立刻重连才不会撞 4410
                        if item.get("type") == "restart" and is_focus and focus_holders.get(account_id) == conn_id:
                            focus_holders.pop(account_id, None)
                        send = ws.send_json(item)
                    else:
                        pts_ms, nal = item
                        send = ws.send_bytes(struct.pack(">Q", int(pts_ms)) + bytes(nal))
                    try:
                        await asyncio.wait_for(send, extension.STREAM_SEND_TIMEOUT_S)
                    except asyncio.TimeoutError:
                        extension.log.warning("#34 发帧超过 %.0fs account=%s conn=%s ⇒ 按掉线处理、关 WS",
                                    extension.STREAM_SEND_TIMEOUT_S, account_id, conn_id)
                        # 先摘订阅:不再给这条卡住的连接排帧
                        await release_session()
                        return await close_socket(ws, extension.WS_CLOSE_RECV_TIMEOUT, "client_too_slow:画面帧发送超时")
                # 通道结束(账号重启拆掉画面服务)时把这条空连接关掉。
                # 页面才会重连，而不是停在硬解 0 帧的黑画布上。
                await close_socket(ws, 1001, "画面通道已关闭")

            pump = asyncio.create_task(pump_frames(), name=f"stream:{account_id}:{conn_id}")
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await ws.close(code=extension.WS_CLOSE_BAD_FRAME, reason="控制帧须为 JSON")
                    return
                if not isinstance(msg, dict) or msg.get("type") not in extension.STREAM_CONTROL_TYPES:
                    await ws.close(code=extension.WS_CLOSE_BAD_FRAME, reason=f"type 须为 {'|'.join(extension.STREAM_CONTROL_TYPES)}")
                    return
                if msg["type"] == "profile":
                    if msg.get("profile") not in extension.STREAM_PROFILES:
                        await ws.close(code=extension.WS_CLOSE_BAD_FRAME, reason="profile 取值非法")
                        return
                if msg["type"] in extension.STREAM_INJECT_TYPES and not p.can("write"):
                    # R6-72:观看是 R,注入须 W;不够级别 ⇒ 先留痕(不下发)再关 WS
                    _audit_stream_input(agent, p, account_id, msg, via="ws_rejected")
                    await ws.close(code=extension.WS_CLOSE_FORBIDDEN, reason="forbidden:画面注入须 W 级令牌")
                    return
                _audit_stream_input(agent, p, account_id, msg, via="ws")
                if msg["type"] in extension.STREAM_INJECT_TYPES:
                    from ...adapters.qidian.ui import serial_of
                    try:
                        async with DeviceWriters().writing(serial_of(account_id), owner=input_owner, takeover=msg.get("takeover") is True,
                                valid=lambda: identity(account_id) == stream_identity):
                            submitted = await drain(session.control(msg))
                        if submitted is False:
                            await ws.send_json({"type":"input_status","accepted":False,"reason":"device_rejected"})
                        elif msg.get("takeover") is True:
                            await ws.send_json({"type":"input_status","accepted":True})
                    except WriterChanged:
                        await ws.send_json({"type":"input_status","accepted":False})
                        continue
                else:
                    await session.control(msg)
        except (WebSocketDisconnect, RuntimeError):
            return
        finally:
            if pump is not None:
                pump.cancel()
            await release_session()

    @app.post(f"{P}/accounts/{{account_id}}/stream/input")
    async def stream_input(request: Request, account_id: str):
        """#35,级别 W:``{type:'tap|swipe|key|text', …}`` —— **无 WS 时的 REST 注入兜底**(C-08)。

        00 §8.1 R-06:注入类在 ``login_required`` / ``logging_in`` 下**照常允许**(登录本来就要点滑块、填短信码),
        **不过 GATE**,但逐条记 ``audit_log.kind='stream_input'``、``text`` 只留 ``sha8:len``。
        执行体缺省未注入 ⇒ ``503 NOT_READY(stream_backend_missing)``。
        """
        p, body = await read_authorized_json(request, principal, "write", json_or_empty)
        row = _account_or_404(agent, p, account_id)
        request.state.account_id = account_id
        kind = body.get("type")
        if kind not in extension.STREAM_INPUT_TYPES:
            raise invalid_field("/type", "bad_type", f"type 须为 {'|'.join(extension.STREAM_INPUT_TYPES)}")
        if kind in ("tap", "swipe"):
            need = ("x", "y") if kind == "tap" else ("x", "y", "x2", "y2")
            missing = [k for k in need if not isinstance(body.get(k), (int, float)) or isinstance(body.get(k), bool)]
            if missing:
                raise ApiError(400, "INVALID_ARGS", f"{kind} 须带数字 {'/'.join(need)}", reason="bad_coords",
                               extra={"details": [{"pointer": f"/{k}"} for k in missing]})
        reject_invalid(kind == "key" and not isinstance(body.get("keycode"), (int, str)),
                       "/keycode", "bad_keycode", "key 须带 keycode")
        dur = body.get("duration_ms")
        # 控制台长按兜底用(R6-75,02 #35 已登记):缺省 120 ms、上限 5000 ms,由执行体钳
        reject_invalid(kind == "swipe" and dur is not None and (isinstance(dur, bool) or not isinstance(dur, (int, float)) or dur < 0),
                       "/duration_ms", "bad_duration", "duration_ms 须为非负数字")
        reject_invalid(kind == "text" and not isinstance(body.get("text"), str),
                       "/text", "bad_text", "text 须带 text 字符串")
        if row["state"] not in (*extension.LOGIN_PHASE_STATES, "running", "degraded"):
            raise ApiError(409, "NOT_APPLICABLE", f"账号当前 {row['state']},不接受画面注入", reason="bad_state")
        backend: Optional[extension.StreamBackend] = getattr(agent, "stream_backend", None)
        if backend is None:
            _audit_stream_input(agent, p, account_id, body, via="rest_rejected")
            raise ApiError(503, "NOT_READY", "stream_backend_missing:输入回注执行体本期未装配",
                           reason="stream_backend_missing", needs_human=True)
        _audit_stream_input(agent, p, account_id, body, via="rest")
        try:
            if row["channel"] == "qidian":
                from ...adapters.qidian.ui import serial_of
                from ...adapters.qidian.writers import DeviceWriters, drain
                identity = getattr(agent.store, "native_identity", lambda _: {})
                epoch = identity(account_id)
                async with DeviceWriters().writing(serial_of(account_id), owner=object(), takeover=body.get("takeover") is True,
                        valid=lambda: identity(account_id) == epoch):
                    out = await drain(backend.inject(account_id, dict(body)))
            else:
                out = await backend.inject(account_id, dict(body))
        except ValueError as e:                     # 不认识的键名等:参数问题,不冒 500
            raise ApiError(400, "INVALID_ARGS", str(e), reason="bad_input") from e
        except InputRejected as e:
            raise ApiError(409, "NOT_APPLICABLE", str(e), reason="device_rejected") from e
        except (LookupError, RuntimeError, OSError) as e:      # 查不到设备 / adb 失败
            raise ApiError(503, "NOT_READY", f"输入回注失败:{e}", reason="inject_failed") from e
        if out is False or (isinstance(out, dict) and (out.get("ok") is False
                or (body.get("takeover") is True and out.get("skipped")))):
            raise ApiError(409, "NOT_APPLICABLE", "设备未接受本次输入", reason="device_rejected")
        return {"ok": True, "account_id": account_id, "type": kind, "result": json_safe(out or {})}


def _audit_stream_input(agent, p: Principal, account_id: str, msg: dict[str, Any], *, via: str) -> None:
    """00 §8.1 R-06 / 02 §2.2.2:画面注入类**逐条留痕**,``text`` 只记 ``sha8:len``(登录密码不许落审计)。"""
    safe = {k: v for k, v in msg.items() if k != "text"}
    if isinstance(msg.get("text"), str):
        safe["text"] = f"{extension._sha8(msg['text'])}:{len(msg['text'])}"
    _audit(agent, p, f"stream.{msg.get('type')}", account_id=account_id, detail={"via": via, **safe}, kind="stream_input")


def _ws_principal(agent, ws: WebSocket) -> Optional[Principal]:
    """WS 握手鉴权(与 `/events` 同一套):``Authorization`` 头或 ``?token=``;HMAC 走 ``?app_id&ts&nonce&sig``。"""
    transport = "local" if (ws.client and ws.client.host in ("127.0.0.1", "::1")) else "http"
    token = websocket_bearer(ws) or ws.query_params.get("token", "")
    row = agent.store.api_client_by_token(token) if token else None
    if row is None:
        return None
    from ..auth import require_client_ip
    try:
        require_client_ip(row, ws.client.host if ws.client else None)
    except ApiError:
        return None
    return principal_from_row(row, transport=transport)


async def _ws_close(ws: WebSocket, code: int, reason: str, *, accepted: bool = False) -> None:
    """🔴 **先 `accept()` 再 `close(code)`** —— 在 accept 之前 close,客户端只看得到 `1006`(上一批 E-05 的教训)。"""
    if not accepted:
        try:
            await ws.accept(subprotocol=extension.STREAM_SUBPROTOCOL)
        except Exception:
            return
    await close_socket(ws, code, reason)
