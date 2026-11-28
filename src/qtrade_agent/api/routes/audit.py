from __future__ import annotations
import json
from email.utils import formatdate
from typing import Any, Optional

from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import app as api
from ... import __version__ as AGENT_VERSION
from ...hmac_inbound import has_hmac_headers
from ...ids import ulid
from ...maintenance import DiskFullError
from ...store import SeqExhausted
from ..auth import Principal, require_account
from ..http import (
    ApiError, JSONResponse, Request, Response, _error_body, invalid_field, parse_cursor,
    reject_invalid, time_range,
)
from ..serialize import csv_rows, encode_cursor


def register(app, prefix, agent, _principal):
    # ------------------------------------------------------------------ #95 审计(02 §3.4.6)
    AUDIT_KINDS = ("command", "api", "system", "stream_input")      # C-40 加 kind;stream_input = R-06 画面注入留痕

    def query_list_audit(p, kind, actor, account_id, action, since, until, limit, cursor, fmt):
        if kind is not None and kind not in AUDIT_KINDS:
            raise invalid_field("/kind", "bad_kind", f"kind 须为 {'|'.join(AUDIT_KINDS)}")
        since_ms, until_ms = time_range(since, until)
        if account_id:
            require_account(p, account_id)
        actor = (actor or None) if p.can("admin") else p.actor  # 非 A 级只看自己(``?actor=`` 无效)
        filters = [("kind=?", kind or None), ("account_id=?", account_id or None), ("action=?", action or None),
                   ("ts_ms >= ?", since_ms), ("ts_ms <= ?", until_ms), ("actor=?", actor)]
        if cursor:
            filters.append(("id < ?", int(parse_cursor(cursor)[1])))
        active = [(predicate, value) for predicate, value in filters if value is not None]
        sql = "SELECT * FROM audit_log WHERE 1=1" + "".join(" AND " + key for key, _ in active) + " ORDER BY id DESC LIMIT ?"
        params = [value for _, value in active] + [limit]
        rows = [dict(r) for r in agent.store.con.execute(sql, params).fetchall()]
        if fmt == "csv":
            return Response(content=_audit_csv(rows), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": 'attachment; filename="audit.csv"'})
        reject_invalid(fmt not in (None, "json"), "/fmt", "bad_fmt", "fmt 须为 json|csv")
        nxt = encode_cursor(rows[-1]["ts_ms"], str(rows[-1]["id"])) if len(rows) == limit else None
        return {"ok": True, "data": rows, "next_cursor": nxt}

    api.register_list_audit(app, _principal, query_list_audit)

    AUDIT_CSV_COLS = ("id", "ts_ms", "kind", "transport", "actor", "action", "account_id", "trace_id", "result_code", "detail_json")

    def _audit_csv(rows: list[dict[str, Any]]) -> str:
        return csv_rows(AUDIT_CSV_COLS, ([row.get(column) for column in AUDIT_CSV_COLS] for row in rows))

def settings_audit(agent, principal, group, operation, target_id, **updates):
    detail = {"group": group, "op": operation, "id": target_id, **updates}
    record_api_audit(agent, principal, "settings.update", detail)


_READ_CLOCK = object()


def record_api_audit(agent, principal, action, detail, *, now_ms=_READ_CLOCK):
    agent.store.insert_audit(kind="api", transport=principal.transport, actor=principal.actor, action=action,
                             result_code="OK", detail=detail, now_ms=agent.clock() if now_ms is _READ_CLOCK else now_ms)


def error_response(error, trace_id=None):
    body = _error_body(error.code, error.message, reason=error.reason, retryable=error.retryable,
                       needs_human=error.needs_human, trace_id=trace_id, extra=error.extra)
    return JSONResponse(status_code=error.http_status, content=body)


def _with_version_headers(cfg, caps_version, resp: Response) -> Response:
    resp.headers["X-QT-Api-Version"] = cfg.api.api_version
    resp.headers["X-QT-Agent-Version"] = AGENT_VERSION
    resp.headers["X-QT-Capabilities-Version"] = caps_version     # 02 §3.10:三处下发(/capabilities、/system/version、响应头)
    return resp


def register_http(app, prefix, agent, cfg, caps_version):
    # ------------------------------------------------------------------ 横切:版本头 / 错误信封 / 审计
    @app.middleware("http")
    async def versions_and_audit(request: Request, call_next):
        started = agent.clock()
        # 🔴 每个请求一个 trace_id:调用方给了 `X-Trace-Id` 就采纳它,否则本地生成。
        # 它同时进**审计行**与**响应体**(成功响应也带,见 `_inject_trace_id`),这样现场拿着界面上那串
        # 就能直接在 audit_log 里找到对应行(联调交接 S-16:此前成功响应不回 trace_id,两边对不上)。
        request.state.trace_id = (request.headers.get("X-Trace-Id") or "").strip() or ulid(started)
        api_min = request.headers.get("X-QT-Api-Min")
        if api_min:
            try:
                want_major, want_minor = (int(x) for x in api_min.split(".")[:2])
                have_major, have_minor = (int(x) for x in cfg.api.api_version.split(".")[:2])
            except ValueError:
                want_major = want_minor = have_major = have_minor = 0
            if want_major != have_major or want_minor > have_minor:
                resp = JSONResponse(status_code=426, content=_error_body("UPGRADE_REQUIRED", f"需要 API {api_min},当前 {cfg.api.api_version}",
                                                                         reason="api_version", trace_id=request.state.trace_id))
                return _with_version_headers(cfg, caps_version, resp)
        # §3.4 通用行:「鉴权 `Authorization: Bearer <token>`;**公网入站加 HMAC(§3.5)**」——
        # HMAC 是与 Bearer **并列的鉴权方式,适用于 `/api/v1` 全部端点**,不只是写指令那两个。
        # 这里在进路由前把签验一次、把 Principal 挂到 request.state,各端点的 `_principal()` 直接取用;
        # **级别判定仍留在端点**(middleware 不知道该端点要 R/W/A),所以这里 `required_level=None`。
        if request.url.path.startswith(prefix) and has_hmac_headers(dict(request.headers)) and getattr(agent, "hmac", None) is not None:
            try:
                res = await agent.hmac.verify(method=request.method, path=request.url.path, query=str(request.url.query or ""),
                                              body=await request.body(), headers=dict(request.headers),
                                              client_ip=request.client.host if request.client else None)
                request.state.principal = res.principal
                request.state.hmac = res
            except ApiError as e:
                resp = error_response(e, request.state.trace_id)
                resp.headers["Date"] = formatdate(agent.clock() / 1000, usegmt=True)      # §3.5:让对方校时
                return _with_version_headers(cfg, caps_version, resp)
        try:
            response = await call_next(request)
        except ApiError as e:
            response = error_response(e, request.state.trace_id)
        except Exception as e:
            # 🔴 **兜底异常处理器**(独立联调 P-4):任何没被上面各 handler 接住的异常,一律包成 00 §10 信封的
            # `INTERNAL`(§8.3 已登记的那个未归类错误码,**不新造原因码**)+ `trace_id`,并把堆栈记进日志。
            # 为什么必须有:裸异常会让 FastAPI 回 `500 text/plain "Internal Server Error"` —— 控制台的
            # `readEnvelope` 拿不到 `code`/`trace_id`(只能显示兜底文案、现场无从按 trace 查审计),
            # 02 §3.4 还注明 500 `INTERNAL` 会触发**自动重试**,而此时连「重试了什么」都查不到。
            # 🔴 **响应体不带堆栈**(§11.9 同源口径:细节只进日志,不进响应);
            # `/system/health` 这个路径按 §3.4 例外① 两种形态都不注入 `trace_id`,这里同样不带。
            api.log.exception("未捕获异常:%s %s trace_id=%s", request.method, request.url.path, request.state.trace_id)
            is_health = request.url.path == f"{prefix}/system/health"
            response = JSONResponse(status_code=500, content=_error_body(
                "INTERNAL", "内部错误,请把 trace_id 交给运维排查" if not is_health else "内部错误",
                reason="unhandled_exception", retryable=True,
                trace_id=None if is_health else request.state.trace_id))
        if has_hmac_headers(dict(request.headers)):
            # §3.5 时钟容差:把服务端时间放进 Date 头让对方校时(成功与 401 skew 都要带,否则对方没法自校)
            response.headers["Date"] = formatdate(agent.clock() / 1000, usegmt=True)
        if request.url.path.startswith(prefix) and request.url.path != f"{prefix}/system/health":
            p: Optional[Principal] = getattr(request.state, "principal", None)
            try:
                agent.store.insert_audit(kind="api", transport=p.transport if p else "http", actor=p.actor if p else "anonymous",
                                         action=f"{request.method} {request.url.path}", account_id=getattr(request.state, "account_id", None),
                                         trace_id=getattr(request.state, "trace_id", None), result_code=str(response.status_code),
                                         detail={"http_status": response.status_code, "cost_ms": agent.clock() - started,
                                                 "ip": request.client.host if request.client else None}, now_ms=agent.clock())
            except Exception as e:     # 审计失败不影响响应
                api.log.warning("audit_log 写入失败: %s", e)
        # `#72 /system/health`:02 §3.4 例外①(R6-62 (b) + Ⅵ W1)逐字 =「**这个路径**(免鉴权摘要与带令牌全量
        # **两种形态都不注入** `trace_id`)」—— 排除**按 path 整端点**做,与带不带令牌无关(两种形态的键集
        # 都由 02 #72 行逐字定死)。总控 2026-09-21 复核裁决:维持本实现,不收窄成「只限免鉴权摘要」。
        if request.url.path == f"{prefix}/system/health":
            return _with_version_headers(cfg, caps_version, response)
        return _with_version_headers(cfg, caps_version, await _inject_trace_id(response, request.state.trace_id))

    async def _inject_trace_id(response: Response, trace_id: str) -> Response:
        """给 JSON 响应体补 ``trace_id``(**成功响应也带**,总控裁决;与错误信封同名字段)。

        已经自带非空 ``trace_id`` 的(``CommandResult``、指令 202)原样不动 —— 那是指令的 trace,比请求级的更准。
        非 JSON 响应(截图字节、CSV 导出)一个字节都不碰。``call_next`` 回的是 streaming 响应,
        读完 ``body_iterator`` 后必须重建一个普通 ``Response``(并去掉旧的 ``content-length``,否则长度对不上)。
        """
        if not response.headers.get("content-type", "").startswith("application/json"):
            return response
        if hasattr(response, "body_iterator"):
            raw = b"".join([chunk async for chunk in response.body_iterator])       # type: ignore[attr-defined]
            rebuilt = True
        else:
            raw, rebuilt = bytes(response.body), False
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict) and not data.get("trace_id"):
            data["trace_id"] = trace_id
            raw = json.dumps(data, ensure_ascii=False).encode()
            rebuilt = True
        if not rebuilt:
            return response
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
        return Response(content=raw, status_code=response.status_code, headers=headers)

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, e: ApiError):
        return _with_version_headers(cfg, caps_version, error_response(e))

    @app.exception_handler(DiskFullError)
    async def _disk_full(request: Request, e: DiskFullError):
        """§2.8.8 / §3.2 R-02:磁盘满 ⇒ HTTP **507** + 结果码 ``DISK_FULL``,信封带 evidence 三个数。"""
        return _with_version_headers(cfg, caps_version, JSONResponse(status_code=507, content=_error_body(
            "DISK_FULL", e.message, reason="disk_full", retryable=False, needs_human=True,
            trace_id=getattr(request.state, "trace_id", None),
            extra={"hint_actions": ["open_env", "run_cleanup"], "evidence": e.evidence()})))

    @app.exception_handler(SeqExhausted)
    async def _seq_exhausted(request: Request, e: SeqExhausted):
        """00 §6 `NN=01–98` 且**永不复用** ⇒ 一个通道累计建满 98 个号后必然建不了。

        这是**可预见的业务边界**,按 00 §8.3/§10 回 `RESOURCE_EXHAUSTED`(资源池不足,**HTTP 409**,
        `retryable=false`);此前 `Store._next_seq` 抛裸 `ValueError` ⇒ `500 text/plain`,控制台只能显示
        「请求失败」,而 500 `INTERNAL` 还会被当成服务器故障**自动重试**(02 §3.4),重试多少次都建不出来。
        `needs_human=true`:要人去清理/归并旧号(软删的号也占着 seq,这是 00 §6 的设计,不是 bug)。
        """
        return _with_version_headers(cfg, caps_version, JSONResponse(status_code=409, content=_error_body(
            "RESOURCE_EXHAUSTED", f"{e.channel} 通道的账号序号已用尽(NN 上限 {e.max_seq},分配后永不复用)",
            reason="seq_exhausted", retryable=False, needs_human=True,
            trace_id=getattr(request.state, "trace_id", None), extra={"channel": e.channel, "max_seq": e.max_seq})))

    #: 未知路由 / 方法不对时的结果码(00 §10;FastAPI 默认的 `{"detail": "Not Found"}` **不是**本项目的信封,
    #: 控制台的 `readEnvelope` 见到它只能退化成「请求失败(HTTP 404)」,trace_id 也对不上日志)
    HTTP_EXC_CODES = {400: "INVALID_ARGS", 401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND",
                      405: "METHOD_NOT_ALLOWED", 409: "RESOURCE_EXHAUSTED", 429: "RATE_LIMITED", 503: "NOT_READY"}

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(request: Request, e: StarletteHTTPException):
        """把框架自己抛的 HTTPException(未知路由 404、方法不对 405…)包成 00 §10 信封。"""
        code = HTTP_EXC_CODES.get(e.status_code, "INTERNAL" if e.status_code >= 500 else "INVALID_ARGS")
        detail = e.detail if isinstance(e.detail, str) else json.dumps(e.detail, ensure_ascii=False)
        message = {404: f"路由不存在:{request.method} {request.url.path}",
                   405: f"方法不被允许:{request.method} {request.url.path}"}.get(e.status_code, detail)
        reason = {404: "unknown_route", 405: "method_not_allowed"}.get(e.status_code, "http_error")
        resp = JSONResponse(status_code=e.status_code, content=_error_body(
            code, message, reason=reason, trace_id=getattr(request.state, "trace_id", None)))
        for k, v in (getattr(e, "headers", None) or {}).items():       # 405 的 Allow 头要留着
            resp.headers[k] = v
        return _with_version_headers(cfg, caps_version, resp)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, e: RequestValidationError):
        """422 校验错误同样包成信封:``INVALID_ARGS`` + 每条 ``details[].pointer``(00 §10 的 pointer 口径)。"""
        details = []
        for err in e.errors():
            loc = [str(x) for x in (err.get("loc") or []) if str(x) not in ("body", "query", "path", "header")]
            details.append({"pointer": "/" + "/".join(loc), "message": err.get("msg", ""), "kind": err.get("type", "")})
        return _with_version_headers(cfg, caps_version, JSONResponse(status_code=422, content=_error_body(
            "INVALID_ARGS", "入参校验未过", reason="validation_error",
            trace_id=getattr(request.state, "trace_id", None), extra={"details": details})))
