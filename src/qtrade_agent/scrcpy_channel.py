from __future__ import annotations
import time
from typing import Any, AsyncIterator, Callable, Optional


class ChannelLifecycle:
    # ---------------------------------------------------------------- H07 告警
    def _subject(self) -> str:
        return f"account:{self.account_id}"

    def foreground(self) -> bool:
        """有前台订阅者(未 pause、未摘下);只 pause 着的 = 后台,H07 不检查(04 H07)。"""
        return any(not s.paused and not s.detached for s in self.subs)

    def h07_ok(self) -> bool:
        """04 H07 口径:前台 + server 进程存活 + 视频 / 控制两条 socket 未 EOF。"""
        proc = self._proc
        return (self.alive and not self.closed and self.foreground()
                and proc is not None and getattr(proc, "returncode", None) is None
                and self._vr is not None and not self._vr.at_eof()
                and self._cr is not None and not self._cr.at_eof())

    def _h07_firing(self, evidence: dict[str, Any]) -> None:
        alerts = self.b.alerts
        if alerts is not None:
            alerts.firing(screen.H07_SCRCPY_STALLED, subject=self._subject(), account_id=self.account_id, evidence=evidence)

    def _h07_resolve(self) -> None:
        alerts = self.b.alerts
        if alerts is not None:
            alerts.resolve(screen.H07_SCRCPY_STALLED, subject=self._subject(), account_id=self.account_id)

    def _spawn_heal(self, why: str, *, notify: bool = True) -> None:
        if self._heal_task is not None and not self._heal_task.done():
            return
        if why in screen.H07_REASONS and self.foreground():
            self._h07_firing({"reason": why})
        self._heal_task = screen.asyncio.create_task(self.restart(notify=notify, why=why),
                                              name=f"scrcpy-heal:{self.account_id}")

    # ---------------------------------------------------------------- 对外动作
    async def start(self) -> None:
        async with self.lock:
            try:
                await self._start_io()
            except BaseException:
                await self._stop_io(remove_forward=False)
                raise

    async def restart(self, *, notify: bool, profile: Optional[str] = None, why: str = "") -> bool:
        """重建 forward + server。``notify`` ⇒ 已连 WS 收 ``{type:'restart'}`` 并摘下(客户端重连);否则保留订阅者续流。"""
        async with self.lock:
            if self.closed:
                return False
            if notify:
                subs, self.subs = list(self.subs), set()
                for s in subs:
                    s.end({"type": "restart"})
            await self._stop_io(remove_forward=True)
            if profile is not None:
                self.profile = profile
            try:
                await self._start_io()
            except Exception as e:
                screen.log.warning("画面流重建失败 account=%s why=%s: %s", self.account_id, why, e)
                if self.b.alerts is not None and self.b.alerts.is_firing(screen.H07_SCRCPY_STALLED, self._subject()):
                    self._h07_firing({"reason": why, "rebuild": "failed", "error": str(e)[-200:]})
                await self._stop_io(remove_forward=False)
                for s in list(self.subs):                   # 留着的订阅者也摘下:让客户端重连,重连时如实拿 4503
                    s.end({"type": "restart"})
                self.subs.clear()
                self._close_locked()
                return False
            for s in self.subs:
                s.waiting_key = True
                s.queue.put_nowait(self.meta())
            if not self.subs:
                self._schedule_idle_stop()
            return True

    async def send_control(self, blobs: list[bytes]) -> None:
        if not blobs:
            return
        async with self._ctrl_lock:
            w = self._cw
            if w is None or not self.alive:
                raise screen.ScrcpyError("控制 socket 未连上")
            for b in blobs:
                w.write(b)
            await w.drain()

    def attach(self, sub: _Sub) -> None:
        """新订阅者从关键帧开始收。通道已出过关键帧 ⇒ 发 RESET_VIDEO 要个新的:缓存的 ``last_key`` 之后
        可能已有 delta,拿它当起点会花屏(RESET 受节流:最长晚 ``reset_min_interval_s`` 才发)。
        还在等首关键帧 ⇒ 不用发,首关键帧就是它的起点;首关键帧最长等 ``frame_timeout_s``(缺省 10 s),
        超时按 H07 重拉 server、所有 WS(含这个新观看者)收 ``{type:'restart'}`` 重连。"""
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        self.subs.add(sub)
        if self.last_key is not None:
            self.request_keyframe("attach")

    def detach(self, sub: _Sub) -> None:
        self.subs.discard(sub)
        if not self.subs and not self.closed:
            self._schedule_idle_stop()

    def _schedule_idle_stop(self) -> None:
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = screen.asyncio.create_task(self._idle_stop(), name=f"scrcpy-idle:{self.account_id}")

    async def _idle_stop(self) -> None:
        await screen.asyncio.sleep(self.b.idle_stop_s)
        async with self.lock:
            if self.subs or self.closed:
                return
            await self._stop_io(remove_forward=True)
            self._close_locked()

    def _close_locked(self) -> None:
        self.closed = True
        if self.b.channels.get(self.account_id) is self:
            self.b.channels.pop(self.account_id, None)

    async def close(self) -> None:
        async with self.lock:
            for s in list(self.subs):
                s.end()
            self.subs.clear()
            await self._stop_io(remove_forward=True)
            self._close_locked()
        for t in (self._idle_task, self._heal_task):
            if t is not None and t is not screen.asyncio.current_task() and not t.done():
                t.cancel()


class SessionControls:
    async def frames(self) -> AsyncIterator[FrameItem]:
        """``(pts_ms, Annex-B)`` 元组;中途 ``dict`` = 要原样发 JSON 的控制消息(新 meta / ``{type:'restart'}``)。"""
        while (item := await self._sub.queue.get()) is not None:
            yield item

    async def control(self, msg: dict[str, Any]) -> bool | None:
        if msg.get("type") in {"touch", "key", "scroll", "text"}:
            from .adapters.qidian.writers import DeviceWriters, InputSession, drain
            owner = getattr(self, "_input_owner", None)
            if owner is None:
                owner = self._input_owner = InputSession()
            async with DeviceWriters().writing(self._ch.serial, owner=owner, takeover=msg.get("takeover") is True):
                return await drain(self._control(msg))
        else:
            await self._control(msg)

    async def _control(self, msg: dict[str, Any]) -> bool | None:
        kind = msg.get("type")
        ch = self._ch
        if kind == "pong":
            return
        if kind == "pause":
            # A.2 待裁决口径:只停转发,两条 socket 都不动(4.1 断视频 ⇒ server 退出、控制也断)
            self._sub.paused = True
            return
        if kind == "resume":
            if self._sub.paused:
                self._sub.paused = False
                self._sub.waiting_key = True
                ch.request_keyframe("resume")             # 画面立刻刷新,不等下一次重绘
            return
        if kind == "profile":
            new = str(msg.get("profile") or "")
            if new in self._b.profiles and new != ch.profile:
                await ch.restart(notify=True, profile=new, why="profile")
            return
        if kind == "text":
            text = msg.get("text")
            if isinstance(text, str) and text and screen.screen_adb.needs_ime(text):
                # R6-99:scrcpy INJECT_TEXT 只能合成 ASCII 按键(server 对中文逐字 `Could not inject char` 丢弃),
                # 含非 ASCII 的整段改走 ADBKeyboard 广播——与 #35 / 企点适配器发消息同一条路;整段一起走保证顺序。
                rc, _ = await screen.screen_adb.ime_input_text(self._b.adb, ch.serial, text)
                if rc != 0:
                    screen.log.warning("画面流文本经 ADBKeyboard 注入失败 account=%s rc=%d", ch.account_id, rc)
                    return False
                return
        blobs = screen.control_bytes(msg, ch.width, ch.height)
        if not blobs:
            # 不认识的键名 / 动作一律丢弃,不落成任何默认键
            screen.log.warning("画面流控制帧丢弃(参数不全或不认识)account=%s type=%s keycode=%r action=%r",
                        ch.account_id, kind, msg.get("keycode"), msg.get("action"))
            return False
        await ch.send_control(blobs)

    async def close(self) -> None:
        self._sub.end()
        self._ch.detach(self._sub)


class ScreenSubscriptions:
    def __init__(self, target_of: Callable[[str], Target], *, adb: Optional[Any] = None,
                 server_jar: str = "/opt/qtrade/scrcpy/scrcpy-server", server_version: str = "4.1",
                 profiles: Optional[dict[str, str]] = None, frame_timeout_s: float = 10.0,
                 key_wait_s: float = 3.0, reset_min_interval_s: float = 2.0, lag_evict_count: int = 3,
                 lag_evict_window_s: float = 10.0, idle_stop_s: float = 5.0, connect_timeout_s: float = 5.0,
                 connect_retry_s: float = 0.1, alerts: Optional[Any] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._target_of = target_of
        self.adb = adb if adb is not None else screen.AsyncAdb()
        self.server_jar = server_jar
        self.server_version = server_version
        self.profiles = dict(profiles or screen.DEFAULT_STREAM_PROFILES)
        self.frame_timeout_s = float(frame_timeout_s)      # 只管开流后等首关键帧(「无帧」不是故障)
        self.key_wait_s = float(key_wait_s)                # RESET_VIDEO 之后等关键帧,超时重拉 server
        self.reset_min_interval_s = float(reset_min_interval_s)   # 同通道两次 RESET_VIDEO 的最小间隔(B1)
        self.lag_evict_count = int(lag_evict_count)        # lag_evict_window_s 内掉队这么多次 ⇒ 摘下发 restart
        self.lag_evict_window_s = float(lag_evict_window_s)
        self.idle_stop_s = float(idle_stop_s)
        self.connect_timeout_s = float(connect_timeout_s)
        self.connect_retry_s = float(connect_retry_s)
        self.clock = clock
        self.alerts = alerts                               # agent.alerts:H07_SCRCPY_STALLED 的产生 / 解除(None = 不告警)
        self.channels: dict[str, _Channel] = {}
        self._open_locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _rank(spec: str) -> tuple[int, int]:
        return screen.parse_profile(spec)

    async def restart(self, account_id: str) -> dict[str, Any]:
        """#101 / H07:有在跑的画面流 ⇒ 真重建 forward + server、已连 WS 收 ``{type:'restart'}``;
        没人在看 ⇒ 只重建 forward,``stream_restarted:false``(没有 server 可重拉,不假装)。"""
        ch = self.channels.get(account_id)
        if ch is not None and not ch.closed:
            ok = await ch.restart(notify=True, why="api")
            return {"forward_rebuilt": bool(ch.forward_ok and ok), "stream_restarted": bool(ok)}
        serial, port = self._target_of(account_id)
        await self.adb.run(serial, "forward", "--remove", f"tcp:{port}", timeout=10.0)
        rc, _ = await self.adb.run(serial, "forward", f"tcp:{port}", "localabstract:scrcpy", timeout=10.0)
        return {"forward_rebuilt": rc == 0, "stream_restarted": False}

    async def capture_png(self, account_id: str) -> bytes:
        serial, _port = self._target_of(account_id)
        return await screen.screen_adb.screencap_png(self.adb, serial)

    async def inject(self, account_id: str, msg: dict[str, Any]) -> dict[str, Any]:
        serial, _port = self._target_of(account_id)
        from .adapters.qidian.writers import DeviceWriters, drain
        async with DeviceWriters().writing(serial, owner=object(), takeover=msg.get("takeover") is True):
            return await drain(screen.screen_adb.adb_input(self.adb, serial, msg))

    async def drop_account(self, account_id: str) -> None:
        """账号重启会拆掉容器里的画面服务。先拆通道，页面收到关闭后再自己重连。"""
        ch = self.channels.get(account_id)
        if ch is None or ch.closed:
            return
        await ch.close()

    async def aclose(self) -> None:
        for ch in list(self.channels.values()):
            try:
                await ch.close()
            except Exception as e:
                screen.log.warning("收画面流出错 account=%s: %s", ch.account_id, e)


from . import screen_scrcpy as screen  # Keep legacy dependency injection working in either module import order.
from .screen_scrcpy import FrameItem, Target, _Sub
