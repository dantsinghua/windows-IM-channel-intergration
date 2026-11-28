from __future__ import annotations
import asyncio
import json
import logging
from typing import Any, Optional, Protocol

from .config import ONEBOT_ACTION_TIMEOUT_S

log = logging.getLogger("qtrade.adapters.qq.onebot")

class OneBotClosed(Exception):
    """传输层连接已断(``recv`` 在连接关闭时抛它,``OneBotClient`` 据此进入重连退避)。"""


class OneBotError(Exception):
    """action 被 napcat 拒绝(``status='failed'``),带 OneBot 的 ``retcode``。"""

    def __init__(self, action: str, retcode: int, message: str = ""):
        super().__init__(f"{action} 失败 retcode={retcode} {message}".strip())
        self.action = action
        self.retcode = retcode
        self.message = message


class OneBotTransport(Protocol):
    """一条 OneBot 正向 WS 连接。实现方只管字节进出,重连/echo 匹配都在 ``OneBotClient``。"""

    async def connect(self, url: str, *, access_token: Optional[str] = None) -> None: ...
    async def send(self, payload: str) -> None: ...
    async def recv(self) -> str:
        """阻塞到下一帧;连接断开抛 ``OneBotClosed``。"""
        ...
    async def close(self) -> None: ...


def ws_url(ws_port: int) -> str:
    """00 §3:napcat OneBot 正向 WS 一律绑 ``127.0.0.1``(``16101–16199``,每 QQ 账号一个)。"""
    return f"ws://127.0.0.1:{ws_port}"


def http_url(http_port: int) -> str:
    """00 §3 / 04 H08 备用探测:``GET http://127.0.0.1:162NN/get_status``。"""
    return f"http://127.0.0.1:{http_port}"

# ---------------------------------------------------------------------- 真实现(可选依赖)
class WebsocketsTransport:
    """``websockets`` 库的薄包装(02 §2.2 技术选型)。开发容器里不用它 —— 一律注入 ``FakeOneBot``。"""

    def __init__(self) -> None:
        self._ws: Any = None

    async def connect(self, url: str, *, access_token: Optional[str] = None) -> None:
        try:
            import websockets                                   # 可选导入:缺包不影响本模块被 import
        except ImportError as e:                                # pragma: no cover - 开发容器不装
            raise OneBotClosed(f"未安装 websockets,无法连接 {url}: {e}") from e
        headers = {"Authorization": f"Bearer {access_token}"} if access_token else None
        try:
            self._ws = await websockets.connect(url, additional_headers=headers, open_timeout=5, proxy=None)
        except Exception:
            raise OneBotClosed("OneBot 连接未就绪") from None

    async def send(self, payload: str) -> None:
        if self._ws is None:
            raise OneBotClosed("未连接")
        await self._ws.send(payload)

    async def recv(self) -> str:
        if self._ws is None:
            raise OneBotClosed("未连接")
        try:
            frame = await self._ws.recv()
        except Exception as e:                                  # pragma: no cover - 真机路径
            raise OneBotClosed(str(e)) from e
        return frame if isinstance(frame, str) else frame.decode("utf-8")

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            finally:
                self._ws = None

class OneBotActions:
    # ---- 收帧
    async def _dispatch(self, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except ValueError:
            log.warning("OneBot 收到非 JSON 帧,丢弃(len=%d)", len(raw))
            return
        echo = frame.get("echo")
        if echo is not None and echo in self._pending:
            fut = self._pending.pop(echo)
            if not fut.done():
                fut.set_result(frame)
            return
        now = self._clock()
        self.last_event_ms = now
        if frame.get("post_type") == "meta_event":
            if frame.get("meta_event_type") == "heartbeat":
                self.last_heartbeat_ms = now
                self.last_status = dict(frame.get("status") or {})
            elif frame.get("meta_event_type") == "lifecycle":
                self.last_lifecycle = frame.get("sub_type")
        if self._on_event is not None:
            try:
                await self._on_event(frame)
            except Exception as e:                              # 单条事件的异常不杀连接(02 §2.2.3:回调只入库与发事件)
                log.exception("OneBot 事件回调异常 post_type=%s: %s", frame.get("post_type"), e)

    def _fail_pending(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    # ---- action
    async def call_action(self, action: str, params: Optional[dict[str, Any]] = None, *,
                          timeout_s: float = ONEBOT_ACTION_TIMEOUT_S) -> Any:
        """任意 action;成功回 ``data``,``status='failed'`` 抛 ``OneBotError``,连接不在/超时抛 ``OneBotClosed``。"""
        if not self.connected:
            raise OneBotClosed(f"未连接,无法调用 {action}")
        self._echo += 1
        echo = str(self._echo)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        payload = json.dumps({"action": action, "params": params or {}, "echo": echo}, ensure_ascii=False)
        try:
            await self._transport.send(payload)
            frame = await asyncio.wait_for(fut, timeout=timeout_s)
        except Exception as exc:
            self._pending.pop(echo, None)
            if isinstance(exc, asyncio.TimeoutError):
                raise OneBotClosed(f"{action} 等待响应超时({timeout_s}s)") from None
            raise
        if frame.get("status") == "failed" or frame.get("retcode", 0) != 0:
            raise OneBotError(action, int(frame.get("retcode", -1)), str(frame.get("message") or frame.get("msg") or ""))
        return frame.get("data")

    # ---- 心跳水位(H08 用)
    def silence_ms(self, now_ms: int) -> Optional[int]:
        """距上一次收到任何 OneBot 帧多久(ms);从没收到过回 ``None``。"""
        return None if self.last_event_ms is None else max(0, now_ms - self.last_event_ms)
