"""``svc`` —— WinAgent **服务**(LocalSystem)的 FastAPI 装配:``/wa/v1`` 全量端点、令牌鉴权、监听绑定规则。

- **HTTP 只在服务里**(02 §2.4):``uvicorn``(``ws="websockets"``),监听 ``{127.0.0.1} ∪ {vEthernet (WSL) 当前 IPv4}``,
  **不绑 ``0.0.0.0``**(00 §3)。绑定集合由 ``netprobe.desired_listen()`` 算,子网变化时 H16 自愈重绑。
- **鉴权**(02 §3.6 表头):``A`` = Agent 令牌、``C`` = 控制台令牌、``I`` = 安装器令牌(安装完即吊销)、``—`` = 无鉴权。
  端点 × 令牌矩阵逐行照 §3.6 的「令牌」列,写在 ``ROUTES`` 里,**改矩阵只改那一张表**。
- **执行体**:``svc`` 直接执行;``user`` 经 §2.4.1 管道转会话代理,**会话代理不在线一律 ``503 NOT_READY``**。
  混合端点(``svc+user``)按 R3-15 拆两半、失败带 ``stage``/``partial``。
- 每个响应带 ``X-WA-Version``(§3.8);**所有调用记 ``wa_audit_log``**(§3.6 表头最后一句)。
- 🔴 探活 ``ping``/``health`` **由服务直接回答,绝不穿管道**(R3-1);``user_agent`` 取自 ``PipeHub`` 的心跳状态。
"""
from __future__ import annotations
import asyncio
import ipaddress
import time
from dataclasses import dataclass, field
from secrets import compare_digest, token_urlsafe
from typing import Any, Callable, Optional
from functools import partial, wraps

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse

from . import API_VERSION, __version__, alerts as A
from .alerts import AlertBuffer
from .audit import ACTOR_AGENT, ACTOR_CONSOLE, ACTOR_INSTALLER, Audit
from .config import WinAgentConfig, write_toml_keys
from .db import Db
from .errors import (
    FORBIDDEN, INTERNAL, INVALID_ARGS, TARGET_NOT_FOUND, UNAUTHORIZED, WaError,
    user_agent_offline,
)
from .ids import trace_id as new_trace_id
from .installer_ops import InstallerOps
from .logfmt import get_logger
from .monitor import Monitor
from .netprobe import NetProbe, PROBE_KINDS, ProbeTargetSpec
from .pipe import PipeHub
from .power import Power
from .vault import Vault
from .wechat import WeChatHostsBlock, WeChatStore

log = get_logger("svc")

ROLE_AGENT = "agent"
ROLE_CONSOLE = "console"
ROLE_INSTALLER = "installer"
ACTOR_BY_ROLE = {ROLE_AGENT: ACTOR_AGENT, ROLE_CONSOLE: ACTOR_CONSOLE, ROLE_INSTALLER: ACTOR_INSTALLER}

# 02 §2.5「超时」(Agent 侧的期望值;服务侧据此给管道 deadline_ms = 本值 − 1s)
TIMEOUT_S = {"ping": 2.0, "health": 2.0, "time": 3.0, "vault": 3.0, "metrics": 3.0, "alerts": 3.0, "net": 3.0,
             "probe_target": 10.0, "probe_round": 60.0, "wsl": 30.0, "wechat_read": 10.0, "wechat_read_scan": 30.0,
             # 快捷键发送约数秒,再加上 10s 读回确认。15s 时消息已经发出,读回还没返回,服务就把会话代理判超时。
             "wechat_send": 45.0,
             "wechat_login_start": 60.0, "wechat_snapshot": 3.0}


@dataclass
class Tokens:
    """两把令牌 + 安装器令牌(C-04/C-05)。值从 Vault 读出后常驻内存,**不写日志**。"""
    agent: Optional[str] = None
    console: Optional[str] = None
    installer: Optional[str] = None
    _operator: Optional[str] = field(default=None, init=False, repr=False)
    _operator_expires_ms: int = field(default=0, init=False)

    def issue_elevated_console(self, now_ms: int) -> tuple[str, int]:
        if self._operator is None or now_ms >= self._operator_expires_ms:
            self._operator = token_urlsafe(32)
            self._operator_expires_ms = now_ms + 300_000
        return self._operator, self._operator_expires_ms

    def console_is_elevated(self, token: Optional[str], now_ms: int) -> bool:
        return bool(token and self._operator and now_ms < self._operator_expires_ms
                    and compare_digest(token.encode(), self._operator.encode()))

    def role_of(self, token: Optional[str], *, now_ms: Optional[int] = None) -> Optional[str]:
        if not token:
            return None
        if self.agent and token == self.agent:
            return ROLE_AGENT
        now = int(time.time() * 1000) if now_ms is None else now_ms
        if (self.console and token == self.console) or self.console_is_elevated(token, now):
            return ROLE_CONSOLE
        if self.installer and token == self.installer:
            return ROLE_INSTALLER
        return None

    def revoke_installer(self) -> None:
        """03:安装完即吊销安装器令牌。"""
        self.installer = None


@dataclass
class SvcDeps:
    """服务装配需要的一组模块;测试里逐个注入假后端版本。"""
    cfg: WinAgentConfig
    db: Db
    audit: Audit
    vault: Vault
    monitor: Monitor
    netprobe: NetProbe
    power: Power
    hub: PipeHub
    wechat_store: WeChatStore
    hosts_block: WeChatHostsBlock
    installer: InstallerOps
    alerts: AlertBuffer
    tokens: Tokens
    agent_id: str = "winagent"
    clock: Callable[[], int] = field(default=lambda: int(time.time() * 1000))
    listen: tuple[str, ...] = ("127.0.0.1",)
    started_ms: int = 0
    #: `winagent.toml` 的落点(R6-88:#43 受控子集改动要写回这里 —— C-43「enabled 全系统唯一真值在 toml」,
    #: 此前只改内存 + DB 快照,服务一重启就丢;None = 不落盘(测试 / --dev)
    config_path: Optional[str] = None
    #: R6-89:服务侧(提权/SYSTEM)结束讲述人。讲述人跑在高完整性级别,会话代理 taskkill 它是拒绝访问;
    #: #33 响应带 `narrator.stop_pending=true` / cancel 带 `narrator_stop_pending=true` 时由服务调用。None = 不具备(测试默认)
    narrator_killer: Optional[Callable[[dict[str, Any]], bool]] = None
    cleanup_native: Any = None


def build_app(d: SvcDeps) -> FastAPI:                       # noqa: C901 —— 端点矩阵天然长,拆开反而看不出对应关系
    app = FastAPI(title="QTrade WinAgent", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    d.started_ms = d.started_ms or d.clock()
    if d.cleanup_native is not None and d.hub.cleanup_manager is None:
        from .cleanup import CleanupManager
        d.hub.cleanup_manager = CleanupManager(d.db, d.cleanup_native, d.hub, clock=d.clock)

    # ------------------------------------------------------------------ 横切:X-WA-Version + trace + 审计 + 错误信封
    @app.middleware("http")
    async def _wrap(request: Request, call_next):           # type: ignore[no-untyped-def]
        request.state.trace_id = request.headers.get("X-Trace-Id") or new_trace_id(d.clock())
        try:
            resp = await call_next(request)
        except WaError as e:                                 # 兜底(路由内一般已自行转换)
            resp = JSONResponse(e.body(request.state.trace_id), status_code=e.http_status)
        resp.headers["X-WA-Version"] = __version__
        return resp

    def auth(request: Request, allow: tuple[str, ...], *, action: str, target: Optional[str] = None,
             require_elevation: bool = False) -> str:
        """按 §3.6「令牌」列校验;记一行 ``wa_audit_log``。返回 role。"""
        raw = request.headers.get("Authorization") or ""
        token = raw[7:].strip() if raw.lower().startswith("bearer ") else None
        now = d.clock()
        role = d.tokens.role_of(token, now_ms=now)
        trace = getattr(request.state, "trace_id", None)
        if role is None:
            d.audit.record(actor="system", action=action, target=target, result=UNAUTHORIZED,
                           ip=_client_host(request), trace_id=trace)
            raise WaError(UNAUTHORIZED, "缺少或无效的 Bearer 令牌", reason="bad_token")
        if role not in allow:
            d.audit.record(actor=ACTOR_BY_ROLE[role], action=action, target=target, result=FORBIDDEN,
                           ip=_client_host(request), trace_id=trace)
            raise WaError(FORBIDDEN, f"该端点只接受 {allow} 令牌", reason="token_role_not_allowed")
        if require_elevation and role == ROLE_CONSOLE and not d.tokens.console_is_elevated(token, now):
            d.audit.record(actor=ACTOR_CONSOLE, action=action, target=target, result=FORBIDDEN,
                           ip=_client_host(request), trace_id=trace)
            raise WaError(FORBIDDEN, "此操作需要管理员权限，请在提权控制台重试",
                          reason="elevation_required")
        d.audit.record(actor=ACTOR_BY_ROLE[role], action=action, target=target, ip=_client_host(request), trace_id=trace)
        return role

    async def via_pipe(method: str, params: dict[str, Any], *, timeout_s: float, request: Request,
                       target: Optional[str] = None) -> Any:
        """纯 ``user`` 端点:一一映射下发管道(02 §2.4.1「帧格式」行)。离线 → 503 NOT_READY。"""
        return await d.hub.call(method, params, timeout_s=timeout_s,
                                trace_id=getattr(request.state, "trace_id", None), target=target)

    async def _sync_wechat_module_on_holder(s) -> None:                    # type: ignore[no-untyped-def]
        """R6-88:会话代理一上线就把服务侧的微信模块开关(C-43 真值)推过去。
        否则会话代理只认它自己启动时读到的 toml:用户登录桌面前控制台已经启用过模块、或服务/会话代理任一方重启过,
        两边就各说各话 —— 控制台看到「微信模块:未启用 / 尚未确认已启用」,而服务 health 又说 enabled。"""
        await d.hub.call("wechat.module", {"enabled": d.cfg.wechat.enabled}, timeout_s=TIMEOUT_S["wsl"], trace_id=None)

    if _sync_wechat_module_on_holder not in d.hub.on_holder:
        d.hub.on_holder.append(_sync_wechat_module_on_holder)
    d.hub.welcome_extras = lambda: {"wechat_enabled": d.cfg.wechat.enabled}   # 握手即对齐(主路径);上面的推送是兜底

    from .svc_routes import host_controls, vault, wechat_control
    call_user = user_commands(auth, via_pipe, TIMEOUT_S)
    # ================================================================== #1 ping(—,svc)
    @app.get("/wa/v1/ping")
    async def ping() -> dict[str, Any]:
        """无鉴权,故**只回这些**(04 §2.8.2 ``winagent_from_wsl`` 就探它,判据 = 200 且 body 里 ``agent_id`` 匹配)。"""
        return {"agent_id": d.agent_id, "version": __version__, "time": d.clock(), "listen": list(d.listen)}

    # ================================================================== #2 health(A/C,svc)
    @app.get("/wa/v1/health")
    @authorized(auth, (ROLE_AGENT, ROLE_CONSOLE), action="health")
    async def health(request: Request):                      # type: ignore[no-untyped-def]
        wechat_mod = "enabled" if d.cfg.wechat.enabled else "disabled"
        if d.cfg.wechat.enabled and not d.hub.user_agent_online:
            wechat_mod = "offline"                           # 会话代理不在线 ⇒ 微信模块 offline(#2 枚举第三值)
        return {"ok": True, "version": __version__, "api_version": API_VERSION,
                "uptime_s": max(0, (d.clock() - d.started_ms) // 1000),
                "user_agent": d.hub.user_agent_online,       # 🔴 取自服务维护的心跳状态,不穿管道(R3-1)
                "user_session": d.hub.user_session_view(),
                "modules": {"vault": "ok", "monitor": "ok", "netprobe": "ok", "power": "ok",
                            "wslctl": "ok" if d.hub.user_agent_online else "offline", "wechat": wechat_mod},
                "checks": d.monitor.health_checks(),        # R6-58 (ao):恒八键,没跑过的给 None(不是动态字典)
                "host": d.monitor.host_snapshot()}

    # ================================================================== #3 version(A/C,svc)
    @app.get("/wa/v1/version")
    @authorized(auth, (ROLE_AGENT, ROLE_CONSOLE), action="version")
    async def version(request: Request):                     # type: ignore[no-untyped-def]
        wsl_version = None
        if d.hub.user_agent_online:
            try:
                wsl_version = await via_pipe("wsl.version", {}, timeout_s=TIMEOUT_S["wsl"], request=request)
            except WaError:
                wsl_version = None                           # 会话代理不在线则该字段 null(#3 逐字)
        h = d.hub.holder
        return {"svc_version": __version__, "user_agent_version": h.version if h else None,
                "api_version": API_VERSION, "wsl_version": wsl_version}

    # ================================================================== #4 time(A,svc)
    @app.get("/wa/v1/time")
    @authorized(auth, (ROLE_AGENT,), action="time")
    async def wa_time(request: Request):                     # type: ignore[no-untyped-def]
        sysb = d.monitor._sys                                 # noqa: SLF001 —— monitor 拥有 SysBackend,这里只读
        return {"now_ms": d.clock(), "tz_offset_min": sysb.tz_offset_min(),
                "last_resume_ms": sysb.last_resume_ms(),      # R3-5:Agent 靠轮询它感知主机唤醒
                "w32time": sysb.w32time()}

    # ================================================================== #5 metrics(A,svc)
    @app.get("/wa/v1/metrics")
    @authorized(auth, (ROLE_AGENT,), action="metrics")
    async def metrics(request: Request, scope: Optional[str] = None, subject: Optional[str] = None,
                      since: Optional[int] = None, until: Optional[int] = None, resolution: str = "raw"):  # type: ignore[no-untyped-def]
        return {"samples": d.monitor.metrics(scope=scope, subject=subject, since=since, until=until,
                                             resolution=resolution)}

    @app.post("/wa/v1/metrics/deployment-volumes")
    async def deployment_volumes(request: Request):                            # type: ignore[no-untyped-def]
        """R6-79: read deployment volumes through the installing user's HKCU."""
        from .win.storage import validate_volume_request
        try:
            auth(request, (ROLE_AGENT,), action="metrics.deployment_volumes")
            try:
                query = validate_volume_request(await _json(request))
            except ValueError as exc:
                raise WaError(INVALID_ARGS, "Invalid deployment volume query", reason=str(exc)) from None
            return await via_pipe("metrics.deployment-volumes", query, timeout_s=11.0, request=request)
        except WaError as e:
            return fail(e, request)

    # ================================================================== #6 alerts(A,svc)
    @app.get("/wa/v1/alerts")
    @authorized(auth, (ROLE_AGENT,), action="alerts")
    async def get_alerts(request: Request, since: int = 0, limit: int = 500):    # type: ignore[no-untyped-def]
        return d.alerts.pull(since=since, limit=limit)

    vault.register(app, d, auth)
    host_controls.register(app, d, auth, via_pipe, call_user)
    wechat_control.register(app, d, auth, via_pipe, call_user)

    # ================================================================== #44 audit
    @app.get("/wa/v1/audit")
    @authorized(auth, (ROLE_CONSOLE,), action="audit.read")
    async def audit_page(request: Request, since: Optional[int] = None, until: Optional[int] = None,
                         limit: int = 100, cursor: Optional[int] = None):         # type: ignore[no-untyped-def]
        return d.audit.page(since=since, until=until, limit=limit, cursor=cursor)

    return app


def _bundled_version(d: SvcDeps) -> str:
    """随包微信版本(B-1:4.1.12.26,来源与 sha256 由 03 维护);这里从 ``settings`` 取,缺省用 03 记档值。"""
    return str(d.db.get_setting("wechat.bundled_version") or d.cfg.wechat.bundled_version)


def fail(error: WaError, request: Request) -> JSONResponse:
    return JSONResponse(error.body(getattr(request.state, "trace_id", None)), status_code=error.http_status)


def authorized(auth, roles, *, action):
    """Only authorization failures take the endpoint's local error path."""
    def decorate(endpoint):
        @wraps(endpoint)
        async def checked(request, *args, **kwargs):
            try:
                auth(request, roles, action=action)
            except WaError as error:
                return fail(error, request)
            return await endpoint(request, *args, **kwargs)
        return checked
    return decorate


accepted = partial(JSONResponse, status_code=202)


def wa_response(on_success=None):
    """Adapt a protected operation; construct its success response after the error boundary."""
    def decorate(endpoint):
        @wraps(endpoint)
        async def checked(request, *args, **kwargs):
            try:
                value = await endpoint(request, *args, **kwargs)
            except WaError as error:
                return fail(error, request)
            return on_success(value) if on_success else value
        return checked
    return decorate


def user_commands(auth, via_pipe, timeouts):
    @wa_response()
    async def call(request, method, roles, *, action=None, timeout="wsl", **params):
        auth(request, roles, action=action or method)
        return await via_pipe(method, params, timeout_s=timeouts[timeout], request=request)
    return call


def _client_host(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


def _is_local_or_wsl(host: Optional[str], wsl_subnet: Optional[str]) -> bool:
    """#11 ``vault/read`` 「只接受 loopback / WSL 子网来源」(02 §3.6;05 §2.2.4)。"""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if wsl_subnet:
        try:
            return ip in ipaddress.ip_network(wsl_subnet, strict=False)
        except ValueError:
            return False
    return False


async def _json(request: Request) -> dict[str, Any]:
    try:
        raw = await request.body()
        if not raw:
            return {}
        import json
        body = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        raise WaError(INVALID_ARGS, "请求体不是合法 JSON", reason="bad_json") from e
    if not isinstance(body, dict):
        raise WaError(INVALID_ARGS, "请求体必须是 JSON 对象", reason="bad_json")
    return body
