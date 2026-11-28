"""02 §3.4 第二批「文档写了、API 层没注册」的端点(续 `routes_ext.py`)。

收录(编号以 02 §3.4 为准):#8 `POST /accounts/{id}/purge`、#16 `POST /accounts/{id}/logout`、
#27 `PATCH /accounts/{id}/sessions/{sid}`(+ 兄弟端点 #27b `GET`)、#33 `GET /accounts/{id}/screenshot`、
#34 `GET /accounts/{id}/stream`(WS)、#35 `POST /accounts/{id}/stream/input`、#37 `GET /broadcast/{broadcast_id}`、
#50 `GET /messages/{id}/media/{idx}`、#52 `GET /exports/{job_id}[/file]`、#53 `POST /messages/{id}/asr`、
#54 `POST /messages/purge`、#82 `POST /system/drain`、#83 `POST /system/shutdown`。

🔴 **三条纪律**(与上一批 `routes_ext.py` 同口径):

1. **外部副作用一律经可注入后端**:画面流 `agent.stream_backend`、ASR `agent.asr_backend`、文件系统 `agent.fs`、
   优雅停机 `agent.shutdown_hook`。**缺执行体时诚实回 `503 NOT_READY` + 明确 `reason`**,不伪造帧、不假装删过。
2. **不绕开既有横切**:鉴权 / 错误信封 / 审计 / 幂等 / `trace_id` 全部走 `create_api` 传进来的那一套;
   指令类经 `agent.bus.submit`(GATE 与审计都在总线里)。
3. **不往 `store/` 里加方法**(文件所有权约束,同 `maintenance.py` 的做法):本模块要的几条 SQL 走
   `_tx(store)` 薄封装,复用 ``Store`` 自己的事务与写锁。
"""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import os
import shutil
from typing import Any, Optional

from fastapi import FastAPI

from .. import __version__ as AGENT_VERSION
from ..events import iso8601
from ..maintenance import dir_size_mb
from .auth import ApiError, Principal, require_account, require_level
from ..ids import ulid
from ..models import Command, CommandOrigin
from .http import JSONResponse, Request, _error_body, invalid_field, read_authorized_json, reject_invalid, require_found
from .serialize import json_column
# 薄封装:复用 ``Store`` 自己的事务与写锁(文件所有权约束:不往 ``store/`` 里加方法)。
from ..store.transactions import store_transaction as _tx   # noqa: SLF001 - 见 docstring

log = logging.getLogger("qtrade.api.ext2")

#: #34 画面流子协议(02 #34 逐字,C-08)
STREAM_SUBPROTOCOL = "qtrade-scrcpy-v1"
#: #34 档位(02 #34 逐字)
STREAM_PROFILES = ("thumb", "focus", "focus15", "thumb10")
#: #35 REST 注入的类型(02 #35 逐字)
STREAM_INPUT_TYPES = ("tap", "swipe", "key", "text")
#: #34 控制帧类型(02 #34 逐字)
STREAM_CONTROL_TYPES = ("touch", "key", "scroll", "text", "pause", "resume", "profile", "pong")
#: 00 §8.1 R-06:`login_required` 下允许的**画面注入类**(不过 GATE,但逐条记 `audit_log.kind='stream_input'`)
LOGIN_PHASE_STATES = ("login_required", "logging_in")
#: #54 清理模式(02 #54 逐字)
MESSAGES_PURGE_MODES = ("all", "text_only")
#: #82 等在途指令的默认上限(02 #82:「等在跑指令 ≤30s」)
DRAIN_WAIT_S = 30.0

#: WS 关闭码(owner = 02 §3.4.7:4401 / 4400 / 4409 / 4410 / 4503 / 4403 / 4408 均已登记;客户端分诊见 01 §5.1)
WS_CLOSE_UNAUTHORIZED = 4401
WS_CLOSE_BAD_FRAME = 4400
WS_CLOSE_NOT_APPLICABLE = 4409          # 通道不支持画面流(QQ 拒绝 / 微信 NOT_APPLICABLE)
WS_CLOSE_CONFLICT = 4410                # 同账号已有 focus* 连接(02 #34「后来者 409」的 WS 落点)
WS_CLOSE_NOT_READY = 4503               # 画面流执行体未装配(随包 scrcpy-server 或 adb 不在)
WS_CLOSE_FORBIDDEN = 4403               # R6-72:注入类控制帧须 W 级,令牌级别不够(02 §3.4.7 已登记)
#: #34 单帧发送超时:客户端卡住(TCP 窗口满)⇒ 按掉线处理,摘下订阅并关 WS(第三轮验收 B1)
STREAM_SEND_TIMEOUT_S = 5.0
WS_CLOSE_RECV_TIMEOUT = 4408            # R6-74:客户端接收超时(网络或解码太慢,可重试;替代原 1011)
#: R6-72:#34 控制帧中属「画面注入」的类型 —— 须 W 级(与 #35 REST 兜底对齐);其余(pause/resume/profile/pong)随连接级别
STREAM_INJECT_TYPES = ("touch", "key", "scroll", "text")


class Fs:
    """#8 真删账号目录的执行体协议 —— **可注入**,测试用 `FakeFs`,免得单测真去 `rmtree` 一个目录。"""

    def exists(self, path: str) -> bool:                     # pragma: no cover - 协议声明
        raise NotImplementedError

    def du_mb(self, path: str) -> float:                     # pragma: no cover
        raise NotImplementedError

    def rmtree(self, path: str) -> bool:                     # pragma: no cover
        raise NotImplementedError


class RealFs:
    """缺省实现:真删盘上目录。只会被 #8 用在 ``<accounts_dir>/<account_id>/`` 这一个路径上。"""

    def exists(self, path: str) -> bool:
        return os.path.isdir(path)

    def du_mb(self, path: str) -> float:
        return round(dir_size_mb(path), 3)

    def rmtree(self, path: str) -> bool:
        if not os.path.isdir(path):
            return False
        shutil.rmtree(path, ignore_errors=False)
        return True


class StreamBackend:
    """#34 / #35 画面流与输入回注的执行体协议(04 H07 / 02 #34/#35)。

    真机实现 = ``screen_scrcpy.ScrcpyBackend``,由 ``main`` 在随包 scrcpy-server 与 adb 都在时装配;
    没装配(测试 / 开发容器 / 缺 jar)一律 ``503 NOT_READY(stream_backend_missing)`` / WS ``4503``,**不伪造帧**。

    Fake 只要实现下面两个方法即可编程:

    - ``async open(account_id, *, profile) -> session``,``session`` 需有
      ``meta: dict``(首帧 JSON 的 `{codec,width,height,profile,fps,seq0}`)、
      ``frames() -> AsyncIterator[tuple[int, bytes] | dict]``(``(pts_ms, Annex-B NAL)``;8 字节 PTS 头由本模块拼;
      ``dict`` = 原样发给客户端的 JSON,如换档后的新 meta、``{type:'restart'}``)、
      ``async control(msg: dict)``、``async close()``。
    - ``async inject(account_id, msg: dict) -> dict``(#35 的 REST 兜底,与 #34 控制帧同一条 adb input 路径)。
    """

    async def open(self, account_id: str, *, profile: str) -> Any:        # pragma: no cover - 协议声明
        raise NotImplementedError

    async def inject(self, account_id: str, msg: dict[str, Any]) -> dict[str, Any]:   # pragma: no cover
        raise NotImplementedError


class AsrBackend:
    """#53 `voice_to_text` 的执行体协议(00 §11.13 [NOLLM]:**全程序只有这里用多模态**)。

    🔴 缺省未注入 ⇒ ``503 NOT_READY(asr_backend_missing)``;**本模块自己不出网**,是否本地推理由实现方保证。
    协议:``async transcribe(*, path, mime, media_id) -> {"text": str, "confidence": float|None}``。
    """

    async def transcribe(self, *, path: str, mime: Optional[str], media_id: int) -> dict[str, Any]:   # pragma: no cover
        raise NotImplementedError


def _sha8(text: str) -> str:
    """02 §2.9 脱敏表:进审计的 `text` 只留 `sha8:len`(登录密码不许落审计,00 §8.1 R-06)。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def register_ext2(app: FastAPI, *, agent, cfg, prefix: str, principal, json_or_empty, caps_by_op) -> None:
    """把本模块的端点挂到 ``app``(注册点见 `api/app.py` 的调用处注释)。"""
    P = prefix

    from .routes import account_purge, account_tools, commands, jobs, messages, stream_connection
    account_purge.register(app, agent, P, principal, json_or_empty)
    messages.register_sessions(app, agent, P, principal, json_or_empty)
    account_tools.register_screenshot(app, agent, cfg, caps_by_op, P, principal)
    stream_connection.register(app, agent, P, principal, json_or_empty)
    commands.register_result(app, agent, P, principal)
    messages.register_media_access(app, agent, P, principal)
    jobs.register_downloads(app, agent, P, principal)
    messages.register_asr(app, agent, P, principal)
    account_purge.register_messages(app, agent, P, principal, json_or_empty)
    # ================================================================== #82 / #83 排空与停机
    @app.post(f"{P}/system/drain")
    async def system_drain(request: Request):
        """#82,级别 A:升级前排空(03 §2.13 第 1 步)——**停接新指令 → 等在跑指令 ≤30 s → 停全部账号容器**,
        ``desired_state`` **保留**(升级后按 §2.6 恢复)→ ``{drained:true}``。

        「停接新指令」由本模块的闸门中间件执行(见 `_drain_gate`):置位后指令类端点一律
        ``503 NOT_READY(draining)``。⚠️ **没有逆操作**:02 没给「取消 drain」的端点,恢复受理靠 Agent 重启
        (升级流程本来就会重启)—— 见交接「留给文档方」。
        """
        p, body = await read_authorized_json(request, principal, "admin", json_or_empty)
        try:
            wait_s = float(body.get("timeout_s", DRAIN_WAIT_S))
        except (TypeError, ValueError):
            raise invalid_field("/timeout_s", "bad_timeout", "timeout_s 须为数字")
        reject_invalid(not (0 < wait_s <= 300), "/timeout_s", "bad_timeout", "timeout_s 须在 (0, 300]")
        agent.drained = True                                   # ← 闸门置位:此后指令类端点一律 503
        inflight_before = _bus_inflight()
        waited = 0.0
        while _bus_inflight() > 0 and waited < wait_s:
            await asyncio.sleep(0.05)
            waited += 0.05
        inflight_after = _bus_inflight()
        stopped: list[str] = []
        desired: dict[str, str] = {}
        for row in agent.store.list_accounts():
            if row["state"] in ("stopped", "disabled", "created") or row.get("deleted_ms"):
                continue
            desired[row["id"]] = row.get("desired_state") or "stopped"
            try:
                await agent.accounts.stop(row["id"], graceful=True, actor=p.actor)
                await agent.accounts.wait_idle(row["id"])
                stopped.append(row["id"])
            except Exception as e:
                log.warning("#82 drain 停账号 %s 失败: %s", row["id"], e)
        for aid, want in desired.items():
            # 02 #82「`desired_state` 保留」:`accounts.stop` 会把它置 stopped,这里按 drain 前的值还原,
            # 否则升级后 §2.6 恢复时**原本在跑的账号一个都起不回来**。
            agent.store.set_desired_state(aid, want)
        _audit(agent, p, "system.drain", detail={"inflight_before": inflight_before, "inflight_after": inflight_after,
                                          "stopped": stopped, "waited_s": round(waited, 2)})
        return {"ok": True, "drained": True, "inflight": inflight_after, "inflight_before": inflight_before,
                "waited_s": round(waited, 2), "stopped_accounts": stopped}

    def _bus_inflight() -> int:
        """在途指令数 = 各账号队列里排着的 + 正在等确认的(读不到就当 0,不编造)。"""
        bus = getattr(agent, "bus", None)
        queued = sum(q.qsize() for q in getattr(bus, "_queues", {}).values())
        return queued + len(getattr(bus, "_inflight", {}))

    @app.post(f"{P}/system/shutdown")
    async def system_shutdown(request: Request):
        """#83,级别 A:优雅停机(§2.6);**容器不停**(与 #82 不同)。须 ``confirm:true``。

        执行体 = 可注入的 ``agent.shutdown_hook``(缺省 = ``AgentApp.stop()``);本端点**先把 202 回出去**
        再在后台触发钩子,免得连自己这条响应都被停机掐断。
        """
        p, body = await read_authorized_json(request, principal, "admin", json_or_empty)
        reject_invalid(body.get("confirm") is not True,
                       "/confirm", "confirm_required", "优雅停机须带 confirm:true(停机后控制台会断开)")
        hook = getattr(agent, "shutdown_hook", None) or agent.stop
        _audit(agent, p, "system.shutdown", detail={"hook": getattr(hook, "__name__", type(hook).__name__)})

        async def run() -> None:
            await asyncio.sleep(0)                # 让本请求的响应先写出去
            try:
                out = hook()
                if asyncio.iscoroutine(out):
                    await out
            except Exception as e:
                log.exception("#83 优雅停机失败: %s", e)

        asyncio.create_task(run(), name="system-shutdown")
        return JSONResponse(status_code=202, content={"ok": True, "accepted": True, "stopping": True})
    # ================================================================== #82 的闸门:停接新指令
    #: drain 后仍可用的是只读与运维类;下面这些**新指令**入口一律 503(升级流程要的就是这个)
    DRAIN_BLOCKED = ("/commands", "/send", "/stream/input", "/start", "/restart", "/broadcast/commands")

    @app.middleware("http")
    async def _drain_gate(request: Request, call_next):
        """#82「停接新指令」的落点。未 drain 时**零影响**(直接放行)。"""
        if not (getattr(agent, "drained", False) and request.method == "POST"
                and request.url.path.startswith(P) and request.url.path.endswith(DRAIN_BLOCKED)):
            return await call_next(request)
        trace = getattr(request.state, "trace_id", None) or ulid(agent.clock())
        body = _error_body("NOT_READY", "Agent 正在排空(#82 drain),已停止受理新指令", reason="draining", retryable=True, trace_id=trace)
        # 本闸门在 `versions_and_audit` **外层**(后加的 middleware 在外),版本头要自己补齐,
        # 否则控制台的版本协商在 drain 期间会拿到一个没有 `X-QT-Api-Version` 的响应。
        resp = JSONResponse(status_code=503, content=body)
        resp.headers["X-QT-Api-Version"] = cfg.api.api_version
        resp.headers["X-QT-Agent-Version"] = AGENT_VERSION
        return resp


def job_is_irreversible(row: dict[str, Any]) -> bool:
    """#108:``account_purge`` / ``messages_purge`` 是否已进入**不可逆阶段**(由 `_mark_irreversible` 打标)。

    `api/app.py` 的 ``POST /jobs/{job_id}/cancel`` 用它判 ``409 NOT_CANCELLABLE``(02 #108 逐字)。
    """
    if row.get("kind") not in ("account_purge", "messages_purge"):
        return False
    params = json_column(row, "params_json", {})
    return params.get("irreversible_since_ms") is not None


def note_broadcast(store, *, broadcast_id: str, op: str, actor: str, results: dict[str, Any], now_ms: int) -> None:
    """#36 群发结果的落点,供 #37 查(``settings['broadcast.<id>']``;``jobs.kind`` 的 CHECK 里没有 broadcast)。"""
    try:
        store.settings_set(f"broadcast.{broadcast_id}",
                           {"op": op, "actor": actor, "submitted_at": iso8601(now_ms), "results": results},
                           actor=actor, now_ms=now_ms)
    except Exception as e:      # 群发本身已经成了,汇总落不下来只该少一条查询,不该把 200 变成 500
        log.warning("#36 广播汇总落 settings 失败 broadcast_id=%s: %s", broadcast_id, e)

# ================================================================== 共用件
def _audit(agent, p: Principal, action: str, *, result_code: str = "OK", detail: Optional[dict[str, Any]] = None,
           account_id: Optional[str] = None, kind: str = "api") -> None:
    from .routes_ext import _audit as audit_action
    # 审计失败不影响业务(与 create_api 的 middleware 同口径)
    audit_action(agent, p, action, result_code=result_code, detail=detail, account_id=account_id, kind=kind, logger=log)


def _account_or_404(agent, p: Principal, account_id: str, *, include_deleted: bool = False) -> dict[str, Any]:
    """🔴 ``store.get_account`` 自带 ``deleted_ms IS NULL`` 过滤,取软删行必须走 ``get_account_full``
        (#8 purge 的前置恰恰是「已软删」,用错这个函数会恒 404)。"""
    require_account(p, account_id)
    row = agent.store.get_account_full(account_id) if include_deleted else agent.store.get_account(account_id)
    return require_found(row, "账号不存在:", account_id)


async def _submit_op(agent, cfg, caps_by_op, request: Request, p: Principal, account_id: str, op: str, args: dict[str, Any], *,
                     timeout_ms: Optional[int] = None):
    """把一条**只读类** op 经总线跑掉并返回 `CommandResult`(GATE / 审计 / 幂等都在 `bus.submit` 里)。"""
    cap = caps_by_op.get(op)
    if cap is None:
        raise ApiError(400, "INVALID_ARGS", f"未知能力 op={op!r}", reason="unknown_op")
    require_level(p, "read" if cap["kind"] == "read" else ("admin" if cap["kind"] == "admin" else "write"))
    cmd = Command(account_id=account_id, op=op, args=args, idempotency_key=None, confirm=True,
                  timeout_ms=int(timeout_ms or cfg.bus.default_timeout_ms),
                  origin=CommandOrigin(transport=p.transport, actor=p.actor,
                                       ip=request.client.host if request.client else None),
                  trace_id=ulid(), submitted_at_ms=agent.clock())
    request.state.account_id = account_id
    return await agent.bus.submit(cmd)
