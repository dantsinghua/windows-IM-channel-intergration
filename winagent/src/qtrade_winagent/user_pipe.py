from __future__ import annotations
import asyncio
import time
from typing import Any, Awaitable, Callable, Optional
from .backends import PipeBackend, PipeConn, PipeFrame
from .config import IpcConfig


def _clock_ms():
    from . import pipe
    return int(pipe.time.time() * 1000)


def _pipe_disconnected(error: Exception) -> bool:
    if isinstance(error, ConnectionError):
        return True
    if isinstance(error, OSError) or type(error).__module__ == "pywintypes":
        code = getattr(error, "winerror", None)
        if code is None and error.args:
            code = error.args[0]
        return code in (6, 109, 232, 233, 995)
    return False

# ---------------------------------------------------------------------- 会话代理侧
Handler = Callable[[dict[str, Any]], Awaitable[Any]]


class UserAgentLink:
    """**会话代理侧**的管道客户端:连接 → ``HELLO`` → 处理请求 + 每 ``heartbeat_s`` 发心跳。

    到 ``deadline_ms`` **主动返回 ``TIMEOUT``**(02 §2.4.1「超时」行:会话代理到点自己回,不让服务干等)。
    """

    def __init__(self, backend: PipeBackend, cfg: IpcConfig, *, pipe_name: str, session_id: str, user_sid: str,
                 version: str, pid: int, modules: tuple[str, ...],
                 clock: Callable[[], int] = lambda: _clock_ms(),
                 heartbeat_clock: Callable[[], int] = lambda: time.monotonic_ns() // 1_000_000):
        self._backend = backend
        self._cfg = cfg
        self._pipe_name = pipe_name
        self.session_id = session_id
        self.user_sid = user_sid
        self.version = version
        self.pid = pid
        self.modules = modules
        self._clock = clock
        self._heartbeat_clock = heartbeat_clock
        self.handlers: dict[str, Handler] = {}
        self.conn: Optional[PipeConn] = None
        self.welcome: Optional[dict[str, Any]] = None
        self._control_pending: dict[int, asyncio.Future] = {}
        self._next_control_id = 0
        self._tasks: set[asyncio.Task] = set()                 # 在途 _dispatch;留引用防被 GC,stop() 时取消

    def on(self, method: str, handler: Handler) -> None:
        self.handlers[method] = handler

    async def connect(self) -> dict[str, Any]:
        """返回 ``WELCOME`` 结果;被拒时抛 ``WaError``(``FORBIDDEN``/``BUSY``/``VERSION_MISMATCH``)。"""
        from . import pipe
        if self.conn is not None:
            await self.stop()
        conn = await self._backend.connect(self._pipe_name, peer_sid=self.user_sid)
        self.conn = conn
        await conn.send(pipe.PipeFrame(id=1, method=pipe.HELLO, params={
            "session_id": self.session_id, "user_sid": self.user_sid, "version": self.version,
            "pid": self.pid, "modules": list(self.modules), "capabilities": [pipe.CAPABILITY]}))
        reply = await conn.recv()
        if reply is None or not reply.ok:
            err = (reply.error if reply else None) or {"code": pipe.INTERNAL, "message": "管道握手无响应"}
            raise pipe.WaError(str(err.get("code") or pipe.INTERNAL), str(err.get("message") or ""), reason=str(err.get("reason") or ""),
                          extra={k: v for k, v in err.items() if k in ("holder_user", "retry_after_s")})
        self.welcome = reply.result
        return reply.result

    async def control_call(self, method: str, params: dict, *, timeout_s: float) -> dict:
        from . import pipe
        if method not in pipe.METHODS or pipe.CAPABILITY not in (self.welcome or {}).get("capabilities", []):
            raise pipe.WaError(pipe.FORBIDDEN, "Cleanup control not negotiated or not allowed", reason="cleanup_unavailable")
        conn = self.conn
        if conn is None:
            raise pipe.user_agent_offline()
        self._next_control_id -= 1
        fid = self._next_control_id
        future = pipe.asyncio.get_running_loop().create_future()
        self._control_pending[fid] = future
        try:
            await conn.send(pipe.PipeFrame(id=fid, method=method, params=params))
            frame = await pipe.asyncio.wait_for(future, timeout_s)
            if frame.ok:
                return frame.result
            error = frame.error or {}
            raise pipe.WaError(error.get("code", pipe.INTERNAL), error.get("message", "Cleanup control failed"),
                          reason=error.get("reason", "cleanup_failed"))
        except pipe.asyncio.TimeoutError as exc:
            raise pipe.WaError(pipe.TIMEOUT, "Cleanup receipt unavailable", reason="cleanup_ack_timeout") from exc
        finally:
            self._control_pending.pop(fid, None)

    async def run(self) -> None:
        from . import pipe
        conn = self.conn
        if conn is None:
            return
        async_reads = getattr(conn, "async_reads", False)
        last_ack = self._heartbeat_clock()

        async def receive() -> None:
            nonlocal last_ack
            while self.conn is conn:
                if not async_reads:
                    try:
                        ready = conn.inbound_ready()
                    except Exception as error:
                        if not pipe._pipe_disconnected(error):
                            raise
                        pipe.log.warning("管道入站探测断链", extra={"op": "pipe.run", "code": "DISCONNECTED"})
                        return
                    if not ready:
                        await pipe.asyncio.sleep(0.05)
                        continue
                frame = await conn.recv()
                if frame is None or self.conn is not conn:
                    return
                if frame.id == pipe.HEARTBEAT_ID and frame.method is None and frame.ok is True:
                    last_ack = self._heartbeat_clock()
                elif frame.id < 0 and frame.method is None and type(frame.ok) is bool:
                    future = self._control_pending.get(frame.id)
                    if future is not None and not future.done():
                        future.set_result(frame)
                elif frame.id > 0 and frame.method is not None:
                    task = pipe.asyncio.create_task(self._dispatch(conn, frame), name=f"ua-dispatch-{frame.id}")
                    self._tasks.add(task)
                    task.add_done_callback(self._dispatch_done)
                await pipe.asyncio.sleep(0)

        async def heartbeat() -> None:
            loop = pipe.asyncio.get_running_loop()
            while self.conn is conn:
                if async_reads and self._heartbeat_clock() - last_ack >= self._cfg.offline_after_s * 1000:
                    pipe.log.warning("管道心跳未收到确认", extra={"op": "pipe.heartbeat", "code": "ACK_TIMEOUT"})
                    return
                try:
                    await pipe.asyncio.wait_for(conn.send(pipe.PipeFrame(id=pipe.HEARTBEAT_ID, method=pipe.PING)),
                                                timeout=self._cfg.heartbeat_s)
                except pipe.asyncio.TimeoutError:
                    pipe.log.warning("管道心跳写入超时", extra={"op": "pipe.heartbeat", "code": "WRITE_TIMEOUT"})
                    return
                next_beat = pipe.asyncio.Event()
                timer = loop.call_later(self._cfg.heartbeat_s, next_beat.set)
                try:
                    await next_beat.wait()
                finally:
                    timer.cancel()

        # A blocked write must never pause receiving the frames that free the peer's write buffer.
        workers = (pipe.asyncio.create_task(receive(), name="ua-pipe-receive"),
                   pipe.asyncio.create_task(heartbeat(), name="ua-pipe-heartbeat"))
        try:
            done, _ = await pipe.asyncio.wait(workers, return_when=pipe.asyncio.FIRST_COMPLETED)
            for task in workers:
                if task in done:
                    task.result()
        finally:
            for task in workers:
                task.cancel()
            await pipe.asyncio.gather(*workers, return_exceptions=True)

    async def stop(self, *, expected_connection: PipeConn | None = None) -> None:
        """取消在途请求、关连接并置 ``conn=None``,``run()`` 随之退出。"""
        from . import pipe
        if expected_connection is not None and self.conn is not expected_connection:
            return
        conn, self.conn = self.conn, None
        for future in self._control_pending.values():
            if not future.done():
                future.set_exception(pipe.user_agent_offline())
        self._control_pending.clear()
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        self._tasks.difference_update(tasks)
        try:
            if tasks:
                await pipe.asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if conn is not None:
                await conn.close()

    def _dispatch_done(self, task: asyncio.Task) -> None:
        from . import pipe
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            pipe.log.error("IPC response delivery failed", extra={"op":"pipe.response", "code":"RESPONSE_FAILED",
                                                           "error_type":type(task.exception()).__name__})

    async def _dispatch(self, conn: PipeConn, frame: PipeFrame) -> None:
        from . import pipe
        async def reject(error):
            await conn.send(pipe.PipeFrame(id=frame.id, ok=False, error=error))

        h = self.handlers.get(frame.method or "")
        if h is None:
            return await reject({"code": "TARGET_NOT_FOUND", "message": f"未知方法 {frame.method}"})
        budget = (frame.deadline_ms or 30000) / 1000
        try:
            result = await pipe.asyncio.wait_for(h(frame.params), timeout=budget)
        except pipe.asyncio.TimeoutError:
            # 补 reason:让上层区分「管道超时」与「业务错误」;wechat.read 超时游标不变=可续读(R6-111,防误判 KEY_FAIL)
            _reason = "user_handler_timeout"  # A deadline does not prove resumable progress.
            return await reject({"code": pipe.TIMEOUT, "reason": _reason, "message": f"会话代理超过 deadline_ms={frame.deadline_ms}"})
        except pipe.WaError as e:
            return await reject({"code": e.code, "message": e.message, "reason": e.reason})
        except Exception as e:                                    # 任何未预期异常都要变成一帧,不能把管道读死
            # 🔴 必须打完整 traceback:否则 handler 的 INTERNAL 只以 repr 回传给服务、会话代理侧日志空白,
            # 真机排障时根本看不到是哪一步(2026-10-11 微信 login/start 恒 500 即卡在此)。
            pipe.log.exception("会话代理 handler 抛未预期异常", extra={"op": "pipe.dispatch", "code": pipe.INTERNAL,
                                                                "method": frame.method})
            return await reject({"code": pipe.INTERNAL, "message": repr(e)})
        reply = pipe.PipeFrame(id=frame.id, ok=True, result=result)
        try:
            size = len(pipe.json.dumps(reply.to_wire(), ensure_ascii=False).encode("utf-8")) + 1
        except (ValueError, TypeError):
            reply = pipe.PipeFrame(id=frame.id, ok=False, error={"code":pipe.INTERNAL, "message":"Invalid IPC response",
                                                          "reason":"ipc_response_invalid"})
        else:
            if size > self._cfg.max_frame_kb * 1024:
                reply = pipe.PipeFrame(id=frame.id, ok=False, error={"code":pipe.RESOURCE_EXHAUSTED,
                    "message":"Response exceeds IPC frame budget; operation must not be automatically repeated",
                    "reason":"ipc_response_too_large", "retryable":False})
        await conn.send(reply)
