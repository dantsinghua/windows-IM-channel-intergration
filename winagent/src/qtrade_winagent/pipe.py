"""``pipe`` 模块 —— 服务 ⇄ 用户会话代理的内部 IPC(02 §2.4.1,G-06)。

逐字落地的几条:

- **通道**:``\\\\.\\pipe\\qtrade-winagent-user``(与控制台令牌管道**分开**),消息模式,**服务端在服务侧**;
  会话代理启动即连接并发 ``HELLO {session_id, user_sid, version, pid, modules:[wslctl, wechat?]}``,
  服务回 ``WELCOME {ipc_version}``。方向固定「服务 → 会话代理」发请求,会话代理只回响应与心跳。
- **帧格式**:UTF-8 JSON,一帧一条;心跳 ``{id:0, method:"ping"}`` / ``{id:0, ok:true}`` 每 5s;单帧 ≤ 1 MB。
- **超时**:服务按 §2.5 各动作超时**减 1s** 作 ``deadline_ms``;会话代理到点主动返回 ``TIMEOUT``;
  **15s 无心跳 → 服务判会话代理离线**。管道读写一律在线程里(R-09 §2.3.1 ⑤)。
- 🔴 **分级(R2-10 + R3-1)**:控制面探活 ``ping``/``health`` **不经本管道**——由服务直接回答、单次 2s、
  连续 3 次超时才判离线;``user_agent`` 取自**服务维护的心跳状态**。只有数据面才走管道,按各自 ``deadline_ms``。
  **否则拿探活超时会先把 send 打死**(send 本身要 15 s)。本模块因此**不提供**任何「穿管道去问探活」的入口。
- 🔴 **多用户仲裁不是先到先得(R3-12)**:服务对每个来连的会话代理**必须先校验对端进程 SID == 安装用户 SID**,
  非安装用户一律 ``HELLO`` 即拒(``FORBIDDEN {reason:"仅安装用户可控 WSL"}``)——否则任意登录用户的会话代理
  都能抢到 WSL 控制权,那是**提权**。校验通过者里再取**第一个完成 HELLO 的**为持有者(``holder_session_id``),
  其余回 ``BUSY {holder_user}`` 并每 30s 重试;持有者断开后下一位接管。
- **版本**:``HELLO.version`` 主版本须与服务一致,否则回 ``VERSION_MISMATCH`` 并记 ``alert WA_USER_VERSION_MISMATCH``。
- **审计**:每次调度一行 ``wa_audit_log(actor='svc→user', action=method, target, result, trace_id)``。
"""
from __future__ import annotations
import asyncio
import json
import time
import uuid

from .cleanup import CAPABILITY, METHODS
from .user_pipe import Handler, UserAgentLink, _pipe_disconnected
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from . import alerts as A
from .alerts import AlertBuffer
from .audit import ACTOR_SVC_TO_USER, Audit
from .backends import PipeBackend, PipeConn, PipeFrame
from .config import IpcConfig
from .errors import (FORBIDDEN, INTERNAL, RESOURCE_EXHAUSTED, TIMEOUT, VERSION_MISMATCH, WaError, default_flags,
                     user_agent_offline)
from .logfmt import get_logger

log = get_logger("pipe")

IPC_VERSION = "1.0"
HELLO = "HELLO"
WELCOME = "WELCOME"
PING = "ping"
HEARTBEAT_ID = 0
BUSY_RETRY_S = 30                        # 02 §2.4.1:非持有者每 30s 重试
FORBIDDEN_REASON = "仅安装用户可控 WSL"   # 逐字


def method_for_path(path: str) -> str:
    """``/wa/v1/wsl/start`` ⇒ ``wsl.start``(02 §2.4.1「与 /wa/v1 一一映射」;只对**纯 user 端点**成立)。

    混合端点(#19/#25/#26/#27/#37/#46)**不是**一一映射,由各模块自己按 R3-15 拆两半,不走本函数。
    """
    p = path[len("/wa/v1/"):] if path.startswith("/wa/v1/") else path.lstrip("/")
    return p.strip("/").replace("/", ".")


def major(version: str) -> str:
    return version.split(".", 1)[0]


@dataclass
class UserSession:
    """一个已握手的会话代理。``holder`` = 当前持有者(唯一被下发请求的那个)。"""
    session_id: str
    user_sid: str
    version: str
    pid: int
    modules: tuple[str, ...]
    conn: PipeConn
    connected_ms: int
    last_heartbeat_ms: int
    holder: bool = False
    reader: Optional[asyncio.Task] = None
    cleanup_capable: bool = False
    cleanup_owner: Optional[dict[str, Any]] = None
    cleanup_generation: str = field(default_factory=lambda: uuid.uuid4().hex)
    last_heartbeat_tick: int = 0


class PipeHub:
    """**服务侧**的管道枢纽:握手 / SID 校验 / 仲裁 / 心跳 / 请求下发。"""

    def __init__(self, backend: PipeBackend, cfg: IpcConfig, *, pipe_name: str, install_user_sid: str,
                 version: str, alerts: Optional[AlertBuffer] = None, audit: Optional[Audit] = None,
                 clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 heartbeat_clock: Callable[[], int] = lambda: time.monotonic_ns() // 1_000_000):
        self._backend = backend
        self._cfg = cfg
        self._pipe_name = pipe_name
        self._install_user_sid = install_user_sid
        self._version = version
        self._alerts = alerts
        self._audit = audit
        self._clock = clock
        self._heartbeat_clock = heartbeat_clock
        self.sessions: dict[str, UserSession] = {}
        self.holder_session_id: Optional[str] = None
        self.rejected: list[tuple[str, str]] = []            # (reason, sid) —— 便于测试与排障
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0
        self.cleanup_manager = None
        self._control_tasks: set[asyncio.Task] = set()
        self._accept_task: Optional[asyncio.Task] = None
        #: R6-88:会话代理成为持有者后要做的同步(服务 → 会话代理推当前模块开关等);每个回调独立任务,异常只记日志
        self.on_holder: list[Callable[[UserSession], Awaitable[None]]] = []
        self._hook_tasks: set[asyncio.Task] = set()
        #: R6-88:WELCOME 帧里随带的服务侧状态(如 ``{"wechat_enabled": bool}``),会话代理在跑读循环前就能对齐,
        #: 不依赖随后的推送是否赶在 autostart 等慢动作之前被读到
        self.welcome_extras: Callable[[], dict[str, Any]] = lambda: {}

    # ---------------------------------------------------------------- 心跳状态(探活只读它,绝不穿管道)
    @property
    def user_agent_online(self) -> bool:
        """``GET /wa/v1/health.user_agent`` 的真值:**服务维护的心跳状态**(R3-1)。"""
        h = self.holder
        return h is not None and (self._heartbeat_clock() - h.last_heartbeat_tick) <= self._cfg.offline_after_s * 1000

    @property
    def holder(self) -> Optional[UserSession]:
        sid = self.holder_session_id
        return self.sessions.get(sid) if sid else None

    def user_session_view(self) -> Optional[dict[str, Any]]:
        """``GET /wa/v1/health.user_session``(#2:``{sid, user}?``)。"""
        h = self.holder
        return {"sid": h.user_sid, "user": h.session_id, "pid": h.pid, "modules": list(h.modules)} if h else None

    # ---------------------------------------------------------------- 接入 / 握手
    async def start(self) -> None:
        if self.cleanup_manager is not None:
            self.cleanup_manager.start()
        self._accept_task = asyncio.create_task(self._accept_loop(), name="pipe-accept")

    async def stop(self) -> None:
        if self.cleanup_manager is not None:
            await self.cleanup_manager.close()
        tasks = list(self._hook_tasks) + list(self._control_tasks)
        if self._accept_task:
            tasks.append(self._accept_task)
        for s in list(self.sessions.values()):
            if s.reader:
                tasks.append(s.reader)
            await s.conn.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.sessions.clear()
        self.holder_session_id = None

    async def _accept_loop(self) -> None:
        while True:
            conn = await self._backend.serve(self._pipe_name, allow_sid=self._install_user_sid or None)
            try:
                await asyncio.wait_for(self.handshake(conn), timeout=5)
            except asyncio.CancelledError:
                await conn.close()
                raise
            except Exception:                                  # 单个连接出问题不影响下一个
                await conn.close()
                log.exception("握手失败")

    async def handshake(self, conn: PipeConn) -> Optional[UserSession]:
        """收 ``HELLO`` → **先 SID 校验再仲裁** → 回 ``WELCOME`` / ``FORBIDDEN`` / ``BUSY`` / ``VERSION_MISMATCH``。"""
        frame = await conn.recv()
        if frame is None or frame.method != HELLO:
            await conn.close()
            return None
        p = frame.params
        session_id = str(p.get("session_id") or "")
        # ① 安全校验在前(R3-12):对端进程 SID 必须 == 安装用户 SID
        peer = conn.peer_sid or ""
        if not self._install_user_sid or not peer or peer != self._install_user_sid:
            self.rejected.append((FORBIDDEN, peer))
            await conn.send(PipeFrame(id=frame.id, ok=False, error={"code": FORBIDDEN, "reason": FORBIDDEN_REASON,
                                                                    "message": FORBIDDEN_REASON}))
            await conn.close()
            log.warning("拒绝非安装用户的会话代理", extra={"op": "pipe.hello", "code": FORBIDDEN, "kv": {"sid": peer}})
            return None
        # ② 版本:主版本不一致 → VERSION_MISMATCH + alert WA_USER_VERSION_MISMATCH
        ver = str(p.get("version") or "")
        if major(ver) != major(self._version):
            self.rejected.append((VERSION_MISMATCH, peer))
            if self._alerts:
                self._alerts.firing(A.WA_USER_VERSION_MISMATCH, subject="host",
                                    evidence={"svc_version": self._version, "user_version": ver})
            await conn.send(PipeFrame(id=frame.id, ok=False,
                                      error={"code": VERSION_MISMATCH, "message": f"会话代理版本 {ver} 与服务 {self._version} 主版本不一致"}))
            await conn.close()
            return None
        now = self._clock()
        s = UserSession(session_id=session_id, user_sid=peer, version=ver, pid=int(p.get("pid") or 0),
                        modules=tuple(p.get("modules") or ()), conn=conn, connected_ms=now, last_heartbeat_ms=now,
                        last_heartbeat_tick=self._heartbeat_clock())
        # ③ 仲裁:校验通过者里取第一个完成 HELLO 的为持有者;其余 BUSY + 每 30s 重试
        if self.holder_session_id is not None and self.holder_session_id in self.sessions:
            holder = self.sessions[self.holder_session_id]
            self.rejected.append(("BUSY", peer))
            await conn.send(PipeFrame(id=frame.id, ok=False,
                                      error={"code": "BUSY", "holder_user": holder.session_id,
                                             "retry_after_s": BUSY_RETRY_S,
                                             "message": f"WSL 控制权已被会话 {holder.session_id} 持有"}))
            await conn.close()
            return None
        s.cleanup_capable = self.cleanup_manager is not None and CAPABILITY in (p.get("capabilities") or [])
        s.holder = True
        self.sessions[session_id] = s
        self.holder_session_id = session_id
        try:
            extras = dict(self.welcome_extras() or {})
        except Exception:                                      # noqa: BLE001 —— 附带状态算不出不影响握手
            log.exception("WELCOME 附带状态计算失败")
            extras = {}
        extras["capabilities"] = [CAPABILITY] if s.cleanup_capable else []
        await conn.send(PipeFrame(id=frame.id, ok=True, result={**extras, "type": WELCOME, "ipc_version": IPC_VERSION,
                                                                "svc_version": self._version}))
        s.reader = asyncio.create_task(self._read_loop(s), name=f"pipe-read-{session_id}")
        if self._alerts:
            self._alerts.resolve(A.WA_USER_VERSION_MISMATCH, subject="host")
        log.info("会话代理上线", extra={"op": "pipe.hello", "code": "OK", "kv": {"session": session_id}})
        for hook in list(self.on_holder):
            t = asyncio.create_task(self._run_hook(hook, s), name=f"pipe-hook-{session_id}")
            self._hook_tasks.add(t)
            t.add_done_callback(self._hook_tasks.discard)
        return s

    async def _run_hook(self, hook: Callable[[UserSession], Awaitable[None]], s: UserSession) -> None:
        try:
            await hook(s)
        except asyncio.CancelledError:
            raise
        except Exception:                                      # noqa: BLE001 —— 同步失败不影响会话代理在线
            log.exception("会话代理上线同步失败")

    async def _read_loop(self, s: UserSession) -> None:
        try:
            while True:
                frame = await s.conn.recv()
                if frame is None:
                    break
                if frame.id == HEARTBEAT_ID and frame.method == PING:  # Heartbeat direction is explicit.
                    s.last_heartbeat_ms = self._clock()
                    s.last_heartbeat_tick = self._heartbeat_clock()
                    await s.conn.send(PipeFrame(id=HEARTBEAT_ID, ok=True))
                    continue
                if frame.id < 0 and frame.method in METHODS and s.cleanup_capable:
                    task = asyncio.create_task(self._control(s, frame), name="pipe-cleanup-control")
                    self._control_tasks.add(task)
                    task.add_done_callback(self._control_tasks.discard)
                    continue
                if frame.id <= 0 or frame.method is not None or type(frame.ok) is not bool:
                    continue
                fut = self._pending.pop(frame.id, None)
                if fut is not None and not fut.done():
                    fut.set_result(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("管道读循环异常")
        finally:
            self._drop(s)
            await s.conn.close()

    async def _control(self, session: UserSession, frame: PipeFrame) -> None:
        try:
            result = await self.cleanup_manager.control(session, frame.method, frame.params)
            reply = PipeFrame(id=frame.id, ok=True, result=result)
        except WaError as exc:
            reply = PipeFrame(id=frame.id, ok=False, error={"code": exc.code, "message": exc.message, "reason": exc.reason})
        except Exception:
            reply = PipeFrame(id=frame.id, ok=False, error={"code": INTERNAL, "message": "Cleanup control failed",
                                                           "reason": "cleanup_control_failed"})
        try:
            await session.conn.send(reply)
        except Exception:
            log.warning("Cleanup receipt delivery failed", extra={"op": "pipe.cleanup", "code": "DISCONNECTED"})

    def _drop(self, s: UserSession) -> None:
        """持有者断开后下一位接管(仲裁的「接管」半;本实现里下一位是 ``sessions`` 里最早连上的那个)。"""
        self.sessions.pop(s.session_id, None)
        if self.holder_session_id == s.session_id:
            self.holder_session_id = None
            nxt = min(self.sessions.values(), key=lambda x: x.connected_ms, default=None)
            if nxt is not None:
                nxt.holder = True
                self.holder_session_id = nxt.session_id
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(user_agent_offline())
        self._pending.clear()

    # ---------------------------------------------------------------- 下发请求
    async def call(self, method: str, params: Optional[dict[str, Any]] = None, *, timeout_s: float,
                   trace_id: Optional[str] = None, target: Optional[str] = None) -> Any:
        """服务 → 会话代理。``deadline_ms`` = **该动作超时 − 1s**(02 §2.4.1「超时」行);离线一律 503 NOT_READY。"""
        def audit(result):
            if self._audit:
                self._audit.record(actor=ACTOR_SVC_TO_USER, action=method, target=target, result=result, trace_id=trace_id)

        h = self.holder
        if h is None or not self.user_agent_online:
            audit("NOT_READY")
            raise user_agent_offline()
        deadline_ms = max(1000, int(timeout_s * 1000) - 1000)
        self._next_id += 1
        fid = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[fid] = fut
        await h.conn.send(PipeFrame(id=fid, method=method, params=dict(params or {}), trace_id=trace_id,
                                    deadline_ms=deadline_ms))
        try:
            frame: PipeFrame = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError as e:
            self._pending.pop(fid, None)
            audit(TIMEOUT)
            raise WaError(TIMEOUT, f"会话代理在 {timeout_s}s 内未返回({method})", reason="user_agent_timeout") from e
        if frame.ok:
            audit("OK")
            return frame.result
        err = frame.error or {}
        code = str(err.get("code") or INTERNAL)
        audit(code)
        reason = str(err.get("reason") or "")
        retryable, needs_human = default_flags(code, reason)
        if isinstance(err.get("retryable"), bool):
            retryable = err["retryable"]
        if isinstance(err.get("needs_human"), bool):
            needs_human = err["needs_human"]
        raise WaError(code, str(err.get("message") or "会话代理返回错误"), reason=reason,
                      retryable=retryable, needs_human=needs_human, stage="user")
