"""HTTP 分页、请求体及协议错误的共享转换。"""
from __future__ import annotations
import hashlib
import json
import re
from datetime import datetime
from typing import Any, Optional

from fastapi import Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from .auth import ApiError, Principal, principal_from_row, require_account, require_client_ip, require_level
from .serialize import decode_cursor, encode_cursor


def _error_body(code: str, message: str, *, reason: str = "", retryable: bool = False, needs_human: bool = False,
                trace_id: Optional[str] = None, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    body = {"ok": False, "code": code, "error": {"message": message, "reason": reason, "retryable": retryable, "needs_human": needs_human},
            "trace_id": trace_id}
    if extra:
        body["error"].update(extra)
    return body

def _parse_time(v: Optional[str]) -> Optional[int]:
    if v is None or v == "":
        return None
    if v.isdigit():
        return int(v)
    if " " in v and "T" in v:            # 未编码的 "+08:00" 经 URL 解码成空格:容忍
        v = v.replace(" ", "+")
    return int(datetime.fromisoformat(v).timestamp() * 1000)

def parse_cursor(cursor):
    try:
        return decode_cursor(cursor)
    except Exception:
        raise invalid_field("/cursor", "bad_cursor", "cursor 非法")


def _page_window(cursor: Optional[str], since: Optional[str] = None, until: Optional[str] = None
                 ) -> tuple[Optional[tuple[int, str]], Optional[int], Optional[int]]:
    """C-42 统一分页/时间参数的入参解析(02 §3.4 通用段;游标格式 G-16)。

    `cursor` 解不开 → ``400 INVALID_ARGS(bad_cursor)``(客户端只能透传、不能自己构造,格式变了就从头拉);
    `since`/`until` 非法 → ``400 INVALID_ARGS(bad_time)``。
    🔴 `limit` 由各端点的 ``Query(…, ge=1, le=…)`` 把关 —— **不认识就静默忽略**是最危险的那种(页面会以为自己限过量)。
    """
    before = parse_cursor(cursor) if cursor else None
    return before, *time_range(since, until)

def _next_cursor(rows: list[dict[str, Any]], limit: int, *, ts_key: str, id_key: str = "id") -> Optional[str]:
    """C-42 的 ``next_cursor``:**仅在本页满 `limit` 时非空**(#48 逐字),取值 = 本页末行的 ``(排序列, 主键)``。

    🔴 用的是**权限过滤之前**的那一页:过滤后行数变少不代表没有下一页,拿过滤后的行判满页会把后面的页整段吞掉。
    """
    if not rows or len(rows) < limit:
        return None
    last = rows[-1]
    return encode_cursor(int(last.get(ts_key) or 0), str(last[id_key]))

async def _ws_reject(ws: WebSocket, code: int, reason: str) -> None:
    """§3.4.7:握手被拒时也要让客户端**看得到关闭码**(本册只定义 **4401 / 4400**,**没有 4403**;R6-62 (a))。

    🔴 在 ``accept()`` **之前** ``close()``,Starlette/uvicorn 会退化成「拒绝握手」(HTTP 403),
    浏览器与 ws 客户端只看得到 **1006**(异常关闭)—— 控制台 `ws.ts` 的 `onAuthFailed` 因此永远不触发,
    只会按退避无限重连(联调交接 E-05)。所以这里先 ``accept()`` 建连,再带码关闭。
    """
    try:
        await ws.accept()
    except Exception:                    # 对端已经走了:没有可送达的关闭码,直接收手
        return
    await close_socket(ws, code, reason)


async def _json_or_empty(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise ApiError(400, "INVALID_ARGS", "请求体须为 JSON", reason="bad_json")
    return data if isinstance(data, dict) else {}

def invalid_field(pointer: str, reason: str, message: str) -> ApiError:
    """Build the field-level error shared by HTTP request validators."""
    return ApiError(400, "INVALID_ARGS", message, reason=reason, extra={"details": [{"pointer": pointer}]})


def reject_invalid(invalid: bool, pointer: str, reason: str, message: str) -> None:
    if invalid:
        raise invalid_field(pointer, reason, message)

def require_found(value, message_prefix: str, identifier):
    """Format resource identifiers only when the lookup missed."""
    if value is None:
        raise ApiError(404, "TARGET_NOT_FOUND", f"{message_prefix}{identifier}")
    return value

def websocket_bearer(ws: WebSocket) -> str:
    auth = ws.headers.get("Authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""

def accepted_job(job_id):
    return JSONResponse(status_code=202, content={"ok": True, "job_id": job_id})

async def json_object(request):
    body = await request.json()
    if not isinstance(body, dict):
        raise ApiError(400, "INVALID_ARGS", "请求体须为对象", reason="bad_body")
    return body


def time_range(since, until):
    try:
        return _parse_time(since), _parse_time(until)
    except ValueError:
        raise invalid_field("/since", "bad_time", "since/until 须为 ISO 8601 或毫秒")

async def read_authorized_json(request, authorize, level, read_json=None):
    """Check the role before decoding the body, including for malformed requests."""
    principal = authorize(request, level)
    body = await (request.json() if read_json is None else read_json(request))
    return principal, body


_LOOPBACK_ORIGIN_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d{1,5})?$")


def console_cors_origins(configured: tuple[str, ...] | list[str]) -> list[str]:
    """R6-85:把 `[api] console_origins` 过滤成 CORS 放行表 —— 只认 `null`(file://)与回环 http(s) 源,其余静默丢弃。"""
    origins = (str(raw).strip().rstrip("/") for raw in configured or ())
    allowed = (origin for origin in origins if origin == "null" or _LOOPBACK_ORIGIN_RE.match(origin))
    return list(dict.fromkeys(allowed))


async def close_socket(ws, code, reason):
    try:
        await ws.close(code=code, reason=reason)
    except Exception:
        pass


def make_authorizers(agent):
    # ------------------------------------------------------------------ 鉴权
    def _grace_client(token: str) -> Optional[dict[str, Any]]:
        """#92 轮换的**旧凭据宽限期**:``api_clients`` 只有一列 ``secret_hash``,旧 hash 与到期时刻
        统一挂在 ``settings['api_clients.grace']`` 的 ``{app_id: {old_hash, until_ms}}`` 里(单键 map,
        免得为了查一次宽限去扫 settings 的键前缀)。过期、已吊销、已停用的一律不认。"""
        grace = agent.store.settings_get("api_clients.grace") or {}
        if not isinstance(grace, dict) or not grace:
            return None
        h = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = agent.clock()
        for app_id, blob in grace.items():
            if not isinstance(blob, dict) or blob.get("old_hash") != h:
                continue
            if int(blob.get("until_ms") or 0) <= now:
                return None
            row = agent.store.api_client_get(app_id)
            if row and row.get("auth_kind") == "bearer" and row.get("enabled") and not row.get("revoked_ms"):
                return row
        return None

    def _principal(request: Request, required: str = "read") -> Principal:
        """Bearer 与 HMAC 两条路都收口在这里:HMAC 已由 middleware 验过并挂在 ``request.state.principal``,
        **级别判定在这里做**(middleware 不知道各端点要 R/W/A)。"""
        p: Optional[Principal] = getattr(request.state, "principal", None)
        if p is not None:
            require_level(p, required)
            return p
        auth = request.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else request.query_params.get("token", "")
        if not token:
            raise ApiError(401, "UNAUTHORIZED", "缺少 Bearer 令牌", reason="missing_token")
        row = agent.store.api_client_by_token(token) or _grace_client(token)
        if row is None:
            raise ApiError(401, "UNAUTHORIZED", "令牌无效或已过期", reason="bad_token")
        require_client_ip(row, request.client.host if request.client else None)
        p = principal_from_row(row, transport="local" if (request.client and request.client.host in ("127.0.0.1", "::1")) else "http")
        require_level(p, required)
        agent.store.api_client_touch(p.app_id, agent.clock())
        request.state.principal = p
        return p

    async def _principal_async(request: Request, required: str = "read") -> Principal:
        """兼容别名:HMAC 的签验已提前到 middleware,这里只是保留调用点的 ``await`` 形态。"""
        return _principal(request, required)

    return _principal, _principal_async


def authorize_account(principal, request: Request, account_id: str, level: str) -> Principal:
    actor = principal(request, level)
    require_account(actor, account_id)
    request.state.account_id = account_id
    return actor


async def account_write_body(principal, request, account_id, read_json):
    actor = authorize_account(principal, request, account_id, "write")
    return actor, await read_json(request)
