from __future__ import annotations
import asyncio


class ChannelConnection:
    # ---------------------------------------------------------------- 起停(调用方持 self.lock)
    async def _start_io(self) -> None:
        adb = self.b.adb
        rc, out = await adb.run(self.serial, "push", self.b.server_jar, screen.REMOTE_JAR, timeout=30.0)
        if rc != 0:
            raise screen.ScrcpyError(f"push scrcpy-server 失败 rc={rc}: {out.decode('utf-8', 'replace')[-200:]}")
        rc, out = await adb.run(self.serial, "forward", f"tcp:{self.port}", "localabstract:scrcpy", timeout=10.0)
        self.forward_ok = rc == 0
        if rc != 0:
            raise screen.ScrcpyError(f"adb forward tcp:{self.port} 失败 rc={rc}: {out.decode('utf-8', 'replace')[-200:]}")
        self._proc_tail = []
        self._proc = await adb.spawn(self.serial, "shell", f"CLASSPATH={screen.REMOTE_JAR}", "app_process", "/",
                                     screen.SERVER_CLASS, *screen.server_args(self.b.server_version, self.b.profiles[self.profile]))
        self._tasks.append(screen.asyncio.create_task(self._drain_proc(), name=f"scrcpy-log:{self.account_id}"))
        self._vr, self._vw = await self._connect_video()
        # 4.1:server 要把控制 socket 也 accept 完才出流头 ⇒ 必须先连控制,再读头(X1)
        self._cr, self._cw = await screen.asyncio.wait_for(screen.asyncio.open_connection("127.0.0.1", self.port),
                                                    self.b.connect_timeout_s)
        tmo = self.b.connect_timeout_s
        (codec,) = screen.struct.unpack(">I", await screen.asyncio.wait_for(self._vr.readexactly(4), tmo))
        if codec in (screen.CODEC_DISABLED, screen.CODEC_ERROR):
            raise screen.ScrcpyError(f"scrcpy-server 关了视频流(codec_id={codec}): {' | '.join(self._proc_tail[-5:])}")
        if codec != screen.CODEC_H264:
            raise screen.ScrcpyError(f"scrcpy 回的编码不是 h264(codec_id=0x{codec:08x})")
        size = screen.parse_session(await screen.asyncio.wait_for(self._vr.readexactly(12), tmo))
        if size is None:
            raise screen.ScrcpyError("scrcpy 视频流头之后第一包不是 session 包")
        w, h = size
        if not w or not h:
            raise screen.ScrcpyError(f"scrcpy session 包尺寸无效 {w}x{h}")
        self.width, self.height = w, h
        self.config = b""
        self.last_key = None
        self._last_reset = None                            # 新 server:第一次 RESET 不延迟
        self.alive = True
        self._tasks += [screen.asyncio.create_task(self._read_video(), name=f"scrcpy-video:{self.account_id}"),
                        screen.asyncio.create_task(self._drain_control(), name=f"scrcpy-ctrl:{self.account_id}"),
                        screen.asyncio.create_task(self._watch_proc(), name=f"scrcpy-proc:{self.account_id}")]
        # 新 server 自己会出首关键帧(真机 0.27 s);scrcpy_frame_timeout_s 内没来才算 H07
        self._want_key(reset=False, timeout=self.b.frame_timeout_s, why="first_keyframe")
        self._h07_resolve()                                # 两条 socket 连上、流头已读 ⇒ 重建成功
        screen.log.info("画面流已拉起 account=%s serial=%s port=%d %dx%d profile=%s",
                 self.account_id, self.serial, self.port, w, h, self.profile)

    async def _connect_video(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """forward 模式下 server 没 listen 时 adb 也会先接住连接再立刻关 ⇒ 以读到 dummy 字节为准,读不到就重试。"""
        deadline = self.b.clock() + self.b.connect_timeout_s
        last: Optional[BaseException] = None
        while self.b.clock() < deadline:
            if getattr(self._proc, "returncode", None) is not None:
                raise screen.ScrcpyError(f"scrcpy-server 提前退出 rc={self._proc.returncode}: {' | '.join(self._proc_tail[-5:])}")
            try:
                r, w = await screen.asyncio.wait_for(screen.asyncio.open_connection("127.0.0.1", self.port), 1.0)
                try:
                    if len(await screen.asyncio.wait_for(r.readexactly(1), 1.0)) == 1:
                        return r, w
                except (screen.asyncio.IncompleteReadError, screen.asyncio.TimeoutError, ConnectionError) as e:
                    last = e
                w.close()
            except (OSError, screen.asyncio.TimeoutError) as e:
                last = e
            await screen.asyncio.sleep(self.b.connect_retry_s)
        raise screen.ScrcpyError(f"连不上 scrcpy 视频 socket 127.0.0.1:{self.port}: {last!r}")

    async def _stop_io(self, *, remove_forward: bool) -> None:
        self.alive = False
        me = screen.asyncio.current_task()
        for t in self._tasks:
            if t is not me:
                t.cancel()
        for t in self._tasks:
            if t is not me:
                try:
                    await t
                except (screen.asyncio.CancelledError, Exception):
                    pass
        self._tasks = []
        self._key_wait = None
        self._reset_timer = None
        for w in (self._vw, self._cw):
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass
        self._vr = self._vw = self._cr = self._cw = None
        proc, self._proc = self._proc, None
        if proc is not None and getattr(proc, "returncode", None) is None:
            try:
                proc.terminate()
                await screen.asyncio.wait_for(proc.wait(), 3.0)
            except (screen.asyncio.TimeoutError, ProcessLookupError):
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass
            except Exception as e:
                screen.log.warning("收 scrcpy-server 进程出错 account=%s: %s", self.account_id, e)
        if remove_forward:
            await self.b.adb.run(self.serial, "forward", "--remove", f"tcp:{self.port}", timeout=10.0)

    # ---------------------------------------------------------------- 后台任务
    async def _drain_proc(self) -> None:
        stream = getattr(self._proc, "stdout", None)
        if stream is None:
            return
        while line := await stream.readline():
            text = line.decode("utf-8", "replace").rstrip()
            self._proc_tail = (self._proc_tail + [text])[-20:]
            screen.log.debug("scrcpy-server[%s] %s", self.account_id, text)

    async def _drain_control(self) -> None:
        """设备→Agent 的控制消息(剪贴板等)读掉丢弃,免得 socket 缓冲塞满;读到 EOF = server 断了 ⇒ H07 重建。"""
        reader = self._cr
        assert reader is not None
        why: Any = "EOF"
        try:
            while await reader.read(4096):
                pass
        except (ConnectionError, OSError) as e:
            why = e
        if self.alive:
            screen.log.warning("画面流控制 socket 断了 account=%s: %r ⇒ 重建(H07)", self.account_id, why)
            self._spawn_heal("control_eof")

    async def _watch_proc(self) -> None:
        """scrcpy-server 进程退出 ⇒ H07 重建(真机:视频 socket 一断 server 就 rc=0 退出)。"""
        proc = self._proc
        if proc is None:
            return
        rc = await proc.wait()
        if self.alive:
            screen.log.warning("scrcpy-server 进程退出 account=%s rc=%s: %s ⇒ 重建(H07)", self.account_id, rc,
                        " | ".join(self._proc_tail[-5:]))
            self._spawn_heal("server_exit")

    async def _read_video(self) -> None:
        reader = self._vr
        assert reader is not None
        try:
            while True:
                pts_flags, data = await screen.read_packet(reader)
                if pts_flags & screen.FLAG_SESSION:
                    self._on_session(data)
                    continue
                if pts_flags & screen.FLAG_CONFIG:
                    self.config = data
                    continue
                key = bool(pts_flags & screen.FLAG_KEY)
                pts_ms = (pts_flags & screen.PTS_MASK) // 1000
                payload = self.config + data if key else data
                if key:
                    self.last_key = (pts_ms, payload)
                    self._key_seen.set()
                for sub in list(self.subs):
                    if sub.offer(pts_ms, payload, key):
                        self._on_lag(sub)
                if not key and self._anyone_waiting():
                    self.request_keyframe("resync")      # 有订阅者掉队:不会再有自然关键帧,主动要(受节流)
        except (screen.asyncio.IncompleteReadError, ConnectionError, OSError) as e:
            if not self.alive:
                return
            screen.log.warning("画面流视频 socket 断了 account=%s: %r ⇒ 重建(H07)", self.account_id, e)
            self._spawn_heal("video_eof")

    def _on_session(self, hdr: bytes) -> None:
        """编码会话重开(4.1 每次 ``SurfaceEncoder`` 重配都发):尺寸变了 ⇒ 更新宽高、清配置缓存,
        给已连 WS 重发首帧 JSON 并从下一个关键帧重新对齐;尺寸没变只清缓存(新 SPS/PPS 会紧跟着来)。"""
        size = screen.parse_session(hdr)
        self.config = b""
        # 编码器重开后自带配置包 + 关键帧:期间掉队的订阅者等它就行,不再另发 RESET_VIDEO
        self._want_key(reset=False, timeout=self.b.key_wait_s, why="session")
        if size is None or not size[0] or not size[1] or size == (self.width, self.height):
            return
        self.width, self.height = size
        screen.log.info("画面流分辨率变化 account=%s ⇒ %dx%d", self.account_id, *size)
        meta = self.meta()
        for sub in list(self.subs):
            sub.renew(meta)

    def _on_lag(self, sub: _Sub) -> None:
        """订阅者掉队一次(积压已清);``lag_evict_window_s`` 内满 ``lag_evict_count`` 次 ⇒ 摘下、发 restart 让它重连。"""
        now = self.b.clock()
        sub.lags = [t for t in sub.lags if now - t < self.b.lag_evict_window_s] + [now]
        if len(sub.lags) < self.b.lag_evict_count:
            screen.log.info("画面流订阅者掉队(积压已清,等关键帧)account=%s 窗内第 %d 次", self.account_id, len(sub.lags))
            return
        screen.log.warning("画面流订阅者 %.0fs 内掉队 %d 次 account=%s ⇒ 摘下、发 restart 让客户端重连",
                    self.b.lag_evict_window_s, len(sub.lags), self.account_id)
        sub.end({"type": "restart"})
        self.detach(sub)

    def _anyone_waiting(self) -> bool:
        return any(s.waiting_key and not s.paused and not s.detached for s in self.subs)

    # ---------------------------------------------------------------- 关键帧
    def _key_pending(self) -> bool:
        return self._key_wait is not None and not self._key_wait.done()

    def request_keyframe(self, why: str) -> None:
        """要一个新关键帧:发 RESET_VIDEO,``key_wait_s`` 内没来 ⇒ 重拉 server(订阅者留着,收新首帧 JSON)。

        节流(B1):距上次 RESET 不足 ``reset_min_interval_s`` ⇒ 延后到点再发,间隔内的请求合并成这一次;
        本 server 第一次 RESET 不延迟;已在等关键帧(首关键帧 / 上次 RESET / 编码器重开)⇒ 直接并入。"""
        if not self.alive or self._key_pending() or (self._reset_timer is not None and not self._reset_timer.done()):
            return
        wait = 0.0 if self._last_reset is None else self._last_reset + self.b.reset_min_interval_s - self.b.clock()
        if wait <= 0:
            self._send_reset(why)
            return
        task = screen.asyncio.create_task(self._deferred_reset(wait, why), name=f"scrcpy-reset:{self.account_id}")
        self._reset_timer = task
        self._tasks.append(task)

    async def _deferred_reset(self, wait: float, why: str) -> None:
        await screen.asyncio.sleep(wait)
        # 到点时已没人等(期间来过关键帧 / 等待者走了)就不发
        if self.alive and not self._key_pending() and self._anyone_waiting():
            self._send_reset(why)

    def _send_reset(self, why: str) -> None:
        self._last_reset = self.b.clock()
        self._want_key(reset=True, timeout=self.b.key_wait_s, why=why)

    def _want_key(self, *, reset: bool, timeout: float, why: str) -> None:
        if not self.alive or self._key_pending():
            return                                        # 已在等关键帧:来一个就够所有等待者用
        self._key_seen.clear()
        if reset and self._cw is not None:
            self._cw.write(screen.RESET_VIDEO)                   # 同步整条写入,不会与 send_control 的消息交错
        task = screen.asyncio.create_task(self._await_key(timeout, why), name=f"scrcpy-key:{self.account_id}")
        self._key_wait = task
        self._tasks.append(task)

    async def _await_key(self, timeout: float, why: str) -> None:
        try:
            await screen.asyncio.wait_for(self._key_seen.wait(), timeout)
            return
        except screen.asyncio.TimeoutError:
            pass
        if not self.alive:
            return
        first = why == "first_keyframe"
        screen.log.warning("画面流 %.1fs 内没等到关键帧 account=%s why=%s ⇒ 重拉 server", timeout, self.account_id, why)
        # 首关键帧没来 = 开流失败(H07,通知客户端重连);RESET_VIDEO 没回 = 退回重拉,已连 WS 留着收新首帧 JSON
        self._spawn_heal(f"no_keyframe:{why}", notify=first)


from . import screen_scrcpy as screen  # Keep legacy dependency injection working in either module import order.
from .screen_scrcpy import _Sub
