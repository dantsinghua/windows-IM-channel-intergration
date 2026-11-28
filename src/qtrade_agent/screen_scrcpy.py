"""企点画面流执行体(02 #34 / #35 / #101、04 H07 与 §2.7.4「scrcpy 转发」):scrcpy-server 4.1。

拉起(每账号一个 server,端口 = 00 §3 ``16500 + NN``):
``adb push <jar> /data/local/tmp/scrcpy-server.jar`` → ``adb forward tcp:165NN localabstract:scrcpy`` →
``adb shell CLASSPATH=… app_process / com.genymobile.scrcpy.Server 4.1 tunnel_forward=true …`` →
依次连两条 TCP 到 ``127.0.0.1:165NN``:第一条视频、第二条控制。**两条都连上之后** server 才开始出流头
(4.1 ``DesktopConnection.open``:``tunnel_forward`` 下按 video→audio→control 顺序 accept 完才返回,
dummy 字节在 accept 视频后立刻写;``SurfaceEncoder`` 之后才写流头)⇒ 读 dummy → 连控制 → 再读头。

视频 socket(big-endian,4.1 ``device/Streamer.java``):1 字节 dummy → 4 字节 codec id(``send_stream_meta``)
→ 包序列,每包 12 字节头 + 数据:
- ``pts_flags``(8 字节)bit63 置位 = **session 包**:头 12 字节就是 ``int flags(bit31=1, bit0=client resize)
  + int 宽 + int 高``,没有数据段;每次编码会话(重)开都会来一个,分辨率变了 ⇒ 重发首帧 JSON。
- 否则 ``pts_flags`` + 4 字节包长 + Annex-B;bit62 = 配置包(SPS/PPS)、bit61 = 关键帧、低 61 位 PTS 微秒。
真机字节(2026-09-26 redroid 11 探针):``80000000 000002d0 00000500``(session,720×1280,无载荷)→
``4000000000000000 00000021`` + 33 B SPS/PPS → ``2000000000000000|pts`` + 关键帧 → delta ……
转给 #34 时去掉包长、PTS 转毫秒;配置包缓存下来,拼在每个关键帧前面发(02 #34「SPS/PPS 随每个 IDR 重发」)。

关键帧:``i-frame-interval`` 在真机软件编码器上**无效**(整条流只有开头一个关键帧),画面静止时 server 也**一帧不出**。
⇒ 新 WS 接入 / ``resume`` / 慢客户端丢帧重对齐时,向控制 socket 发 ``TYPE_RESET_VIDEO``(=17,无额外字段),
server 重置编码器、再出 session + 配置包 + 关键帧(真机约 63 ms);订阅者只从关键帧开始收。
``key_wait_s``(3 s)内没来 ⇒ 重拉 server。

RESET 节流与掉队(第三轮验收 B1):每次 RESET 都让**所有**观看者的编码器重开、多出一个 IDR(约 20 KB)。
- 同一通道两次 RESET 至少隔 ``reset_min_interval_s``(缺省 2 s);间隔内的请求(掉队 resync / 接入 / resume)
  合并成一次、到点再发;本 server 生命周期内第一次 RESET 不延迟;已在等关键帧时的请求直接并入。
- 订阅者队列硬上限 ``_Sub.QUEUE_MAX``(关键帧也算):满了 = 掉队一次 ⇒ **先清空积压**(首帧 JSON 之类留着),
  来的是关键帧就以它为新起点,是 delta 就等下一个关键帧。
- ``lag_evict_window_s``(10 s)内掉队 ≥ ``lag_evict_count``(3)次 ⇒ 摘下该订阅者、发 ``{type:'restart'}`` 让客户端重连
  (不降档:同账号一个 server,降档要重拉整条流、拖累其它观看者)。

健康(04 H07):server 进程在 + 视频 socket 未 EOF + 控制 socket 未 EOF ⇒ 健康;任一断 ⇒ 重建。
「没有帧」**不是**故障(静止画面本来就 0 帧);``scrcpy_frame_timeout_s`` 只管「开流后等首个关键帧」。
告警(02 §3.7 ``H07_SCRCPY_STALLED`` warn,``subject=account:<id>``):进程退出 / 任一 socket EOF 触发重建时,
该通道有**前台**订阅者(未 pause、未摘下)才 firing(后台 / 无人观看不产生);重建成功(两条 socket 连上、读到流头)
⇒ resolved;重建失败 ⇒ 保持 warn、evidence 带失败 reason。

控制 socket:``touch/scroll/key/text`` 编成 scrcpy 控制消息写进去,**不经任何 shell**。

模型(规格 A.2):同账号一个 server,多条 WS 共享;``focus*`` 同时只 1 条由路由层保证。
``profile`` 切换 / #101 / H07 自愈 = 重建 forward + server(每次都重新 ``adb push`` jar:4.1 启动后自删 jar),
并给已连 WS 发 ``{type:'restart'}`` 让它重连。
``pause`` / ``resume``(**待安琳裁决 A.2 的实现口径**):4.1 下视频 socket 一断 server 就退出、控制也跟着断
(真机坐实),所以 ``pause`` = 只停止向这条 WS 转发帧、两条 socket 都不动(静止时 server 本就不编码,开销可忽略);
``resume`` = 发一次 RESET_VIDEO 让画面立刻刷新。
"""
from __future__ import annotations
import asyncio
import logging
import struct
import time
from typing import Any, AsyncIterator, Callable, Optional, Union

from . import screen_adb
from .alerts import H07_SCRCPY_STALLED
from .screen_adb import AsyncAdb, keycode_of

log = logging.getLogger("qtrade.screen.scrcpy")

REMOTE_JAR = "/data/local/tmp/scrcpy-server.jar"
SERVER_CLASS = "com.genymobile.scrcpy.Server"
CODEC_H264 = 0x68323634                  # "h264"
# 4.1 device/Streamer.java:PACKET_FLAG_SESSION / CONFIG / KEY_FRAME
FLAG_SESSION = 1 << 63
FLAG_CONFIG = 1 << 62
FLAG_KEY = 1 << 61
PTS_MASK = FLAG_KEY - 1
# 4.1 Streamer.writeDisableStream:codec id 位置写 0 = 流被关、1 = server 配置出错
CODEC_DISABLED = 0
CODEC_ERROR = 1

# 控制消息类型(scrcpy ControlMessage)
MSG_INJECT_KEYCODE = 0
MSG_INJECT_TEXT = 1
MSG_INJECT_TOUCH = 2
MSG_INJECT_SCROLL = 3
# 4.1 ControlMessage.TYPE_RESET_VIDEO;ControlMessageReader 里 createEmpty ⇒ 整条消息只有 1 字节类型号
MSG_RESET_VIDEO = 17
RESET_VIDEO = bytes([MSG_RESET_VIDEO])
KEY_ACTIONS = {"down": 0, "up": 1}                       # KeyEvent.ACTION_*
TOUCH_ACTIONS = {"down": 0, "up": 1, "move": 2}          # MotionEvent.ACTION_*
BUTTON_PRIMARY = 1
TEXT_CHUNK_MAX = 300                                     # scrcpy 单条 INJECT_TEXT 上限(字节)
SCROLL_NOTCH_PX = 100.0                                  # 浏览器 wheel 一格 ≈ 100 px ⇒ scrcpy 滚动量 1.0
# 4.1 ControlMessageReader.parseInjectScrollEvent:i16FixedPointToFloat(v) * 16,实际范围 [-16, 16];
# 官方客户端 control_msg.c 编码前先 /16 ⇒ 这里同样先 /16 再编定点
SCROLL_RANGE = 16.0

#: 02 §7.1 ``[adapters.qidian] stream_profiles`` 缺省四档
DEFAULT_STREAM_PROFILES = {"thumb": "540p@5", "thumb10": "540p@10", "focus": "720p@30", "focus15": "720p@15"}
#: 仍按 1 s 传给编码器(无害,server 接受),但真机软件编码器 ``OMX.google.h264.encoder`` 不按它出周期关键帧——
#: **不能依赖**;要关键帧一律发 RESET_VIDEO(见模块说明)。
I_FRAME_INTERVAL_S = 1

#: 触发 H07 告警的重建原因(04 H07 触发列:进程退出或任一 socket EOF)
H07_REASONS = ("server_exit", "video_eof", "control_eof")

Target = tuple[str, int]                                 # (adb serial, 165NN)
FrameItem = Union[tuple[int, bytes], dict[str, Any]]


class ScrcpyError(RuntimeError):
    pass


# ══════════════════════════════════════════════════════════════════ 纯函数(协议字节)
def parse_profile(spec: str) -> tuple[int, int]:
    """``"540p@5"`` → ``(540, 5)``。"""
    res, _, fps = str(spec).strip().lower().partition("@")
    short = int(res.rstrip("p"))
    return short, int(fps)


def profile_params(spec: str) -> dict[str, int]:
    """档位 → scrcpy 的 ``max_size``(长边)/ ``max_fps`` / ``video_bit_rate``。竖屏 9:16:540p ⇒ 960、720p ⇒ 1280。"""
    short, fps = parse_profile(spec)
    long_side = (short * 16 // 9 + 7) // 8 * 8
    bit_rate = max(800_000, int(short * long_side * fps * 0.12))
    return {"max_size": long_side, "max_fps": fps, "video_bit_rate": bit_rate}


def server_args(version: str, spec: str) -> list[str]:
    p = profile_params(spec)
    return [
        version, "tunnel_forward=true", "video=true", "audio=false", "control=true", "video_codec=h264",
        f"max_size={p['max_size']}", f"max_fps={p['max_fps']}", f"video_bit_rate={p['video_bit_rate']}",
        f"video_codec_options=i-frame-interval={I_FRAME_INTERVAL_S}",
        "send_frame_meta=true", "send_stream_meta=true", "send_device_meta=false", "send_dummy_byte=true",
    ]


def _coord(v: Any, size: int) -> int:
    """归一化 0~1 → 视频像素;大于 1 视为已是视频像素。"""
    f = float(v if v is not None else 0)
    px = f * size if 0 <= f <= 1 else f
    return max(0, min(size - 1, int(round(px))))


def _i16fp(v: float) -> int:
    """scrcpy ``sc_float_to_i16fp``:[-1, 1] → 定点 i16(向零截断),满值 0x7FFF。"""
    v = max(-1.0, min(1.0, v))
    return max(-0x8000, min(0x7FFF, int(v * 0x8000)))


def encode_touch(action: str, pointer: int, x: int, y: int, w: int, h: int) -> bytes:
    code = TOUCH_ACTIONS[action]
    pressure = 0 if action == "up" else 0xFFFF
    buttons = 0 if action == "up" else BUTTON_PRIMARY
    return struct.pack(">BBqiiHHHII", MSG_INJECT_TOUCH, code, int(pointer), x, y, w, h, pressure,
                       BUTTON_PRIMARY, buttons)


def encode_scroll(x: int, y: int, w: int, h: int, hscroll: float, vscroll: float) -> bytes:
    """``hscroll`` / ``vscroll`` 是 scrcpy 滚动量(格,[-16, 16]);先 /16 归一化再编定点(服务端再 ×16)。"""
    return struct.pack(">BiiHHhhI", MSG_INJECT_SCROLL, x, y, w, h,
                       _i16fp(hscroll / SCROLL_RANGE), _i16fp(vscroll / SCROLL_RANGE), 0)


def encode_key(action: str, keycode: int) -> bytes:
    return struct.pack(">BBIII", MSG_INJECT_KEYCODE, KEY_ACTIONS[action], keycode, 0, 0)


def encode_text(text: str) -> list[bytes]:
    """按 UTF-8 字符边界切成 ≤300 字节的几条 INJECT_TEXT。"""
    out: list[bytes] = []
    chunk = b""
    for ch in text:
        b = ch.encode("utf-8")
        if len(chunk) + len(b) > TEXT_CHUNK_MAX:
            out.append(chunk)
            chunk = b""
        chunk += b
    if chunk:
        out.append(chunk)
    return [struct.pack(">BI", MSG_INJECT_TEXT, len(c)) + c for c in out]


def control_bytes(msg: dict[str, Any], width: int, height: int) -> list[bytes]:
    """#34 控制帧 → scrcpy 控制消息字节;不认识 / 参数不全回空列表(不猜默认值)。"""
    kind = msg.get("type")
    if kind == "touch":
        action = str(msg.get("action") or "")
        if action not in TOUCH_ACTIONS:
            return []
        pointer = msg.get("pointer")
        pointer = int(pointer) if isinstance(pointer, (int, float)) and not isinstance(pointer, bool) else 0
        return [encode_touch(action, pointer, _coord(msg.get("x"), width), _coord(msg.get("y"), height),
                             width, height)]
    if kind == "scroll":
        x = _coord(msg.get("x", 0.5), width)
        y = _coord(msg.get("y", 0.5), height)
        dx = float(msg.get("dx") or 0) / SCROLL_NOTCH_PX
        dy = float(msg.get("dy") or 0) / SCROLL_NOTCH_PX
        # 浏览器 deltaY>0 = 往下翻(内容上移);Android AXIS_VSCROLL>0 = 往上 ⇒ 取反;水平同理
        return [encode_scroll(x, y, width, height, -dx, -dy)]
    if kind == "key":
        action = str(msg.get("action") or "down")
        code = keycode_of(msg.get("keycode"))
        if action not in KEY_ACTIONS or code is None:
            return []
        return [encode_key(action, code)]
    if kind == "text":
        text = msg.get("text")
        return encode_text(text) if isinstance(text, str) and text else []
    return []


def parse_session(hdr: bytes) -> Optional[tuple[int, int]]:
    """12 字节包头若是 session 包(bit63)⇒ ``(宽, 高)``;否则 None(4.1 客户端 ``sc_demuxer_parse_session``)。"""
    flags, w, h = struct.unpack(">III", hdr)
    return (w, h) if flags & 0x80000000 else None


async def read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """读一包:session 包返回 ``(pts_flags, 12 字节头)``(无数据段);其余返回 ``(pts_flags, 数据)``。"""
    hdr = await reader.readexactly(12)
    pts_flags, size = struct.unpack(">QI", hdr)
    if pts_flags & FLAG_SESSION:
        return pts_flags, hdr
    return pts_flags, await reader.readexactly(size)


def store_target_resolver(store) -> Callable[[str], Target]:
    """账号 → ``(adb serial, 165NN)``;serial / 端口没落库就按 00 §3 由序号推导(不回退到任何固定设备)。"""
    def target_of(account_id: str) -> Target:
        row = store.get_account_full(account_id)
        if row is None or row.get("deleted_ms"):
            raise LookupError(f"账号不存在:{account_id}")
        if row.get("channel") != "qidian":
            raise LookupError(f"{account_id} 不是企点账号,没有画面流")
        seq = row.get("seq")
        serial = row.get("adb_serial") or (f"127.0.0.1:{16000 + int(seq)}" if seq else None)
        port = row.get("stream_port") or (16500 + int(seq) if seq else None)
        if not serial or not port:
            raise LookupError(f"{account_id} 查不到 adb serial / 画面端口")
        return str(serial), int(port)
    return target_of


# ══════════════════════════════════════════════════════════════════ 订阅者 / 通道
class _Sub:
    QUEUE_MAX = 90

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Optional[FrameItem]] = asyncio.Queue()
        self.waiting_key = True
        self.paused = False
        self.detached = False
        self.lags: list[float] = []                     # 掉队时刻(通道按窗口计数,连续掉队 ⇒ 摘下)

    def offer(self, pts_ms: int, data: bytes, key: bool) -> bool:
        """``pause`` 中不转发(socket 不动,A.2 待裁决口径);没对齐到关键帧前只丢不送。

        队列硬上限 ``QUEUE_MAX``(关键帧也算):满了 ⇒ 先清空积压,关键帧就以它为新起点、delta 则丢到下一个
        关键帧(通道发 RESET_VIDEO 要,受节流)。返回 True = 这次掉队了。"""
        if self.paused or self.detached:
            return False
        lagged = self.queue.qsize() >= self.QUEUE_MAX
        if lagged:
            self._drop_backlog()
            self.waiting_key = True
        if not key and self.waiting_key:
            return lagged
        self.waiting_key = False
        self.queue.put_nowait((pts_ms, data))
        return lagged

    def _drop_backlog(self) -> None:
        """丢掉排队的帧,只留 JSON(新首帧 meta 等,客户端必须先收到)。"""
        keep: list[FrameItem] = []
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if isinstance(item, dict):
                keep.append(item)
        for item in keep:
            self.queue.put_nowait(item)

    def renew(self, meta: dict[str, Any]) -> None:
        """新 session:发新首帧 JSON,之后从下一个关键帧开始送。"""
        if self.detached:
            return
        self.waiting_key = True
        self.queue.put_nowait(meta)

    def end(self, last: Optional[dict[str, Any]] = None) -> None:
        if self.detached:
            return
        self.detached = True
        if last is not None:
            self.queue.put_nowait(last)
        self.queue.put_nowait(None)


from .scrcpy_connection import ChannelConnection
from .scrcpy_channel import ChannelLifecycle, ScreenSubscriptions, SessionControls


class _Channel(ChannelConnection, ChannelLifecycle):
    """一个账号的 scrcpy-server:视频读循环、控制写、看门狗(H07)。"""

    def __init__(self, backend: "ScrcpyBackend", account_id: str, serial: str, port: int, profile: str) -> None:
        self.b = backend
        self.account_id = account_id
        self.serial = serial
        self.port = port
        self.profile = profile
        self.width = 0
        self.height = 0
        self.config: bytes = b""
        self.subs: set[_Sub] = set()
        self.lock = asyncio.Lock()
        self.alive = False
        self.closed = False
        self.forward_ok = False
        self.last_key: Optional[tuple[int, bytes]] = None   # 最近关键帧(已拼配置包)
        self._key_seen = asyncio.Event()
        self._key_wait: Optional[asyncio.Task] = None
        self._last_reset: Optional[float] = None           # 上次发 RESET_VIDEO 的时刻(b.clock);节流用
        self._reset_timer: Optional[asyncio.Task] = None   # 节流中延后的那次 RESET(同通道合并成一个)
        self._proc: Any = None
        self._vr: Optional[asyncio.StreamReader] = None
        self._vw: Optional[asyncio.StreamWriter] = None
        self._cr: Optional[asyncio.StreamReader] = None
        self._cw: Optional[asyncio.StreamWriter] = None
        self._tasks: list[asyncio.Task] = []
        self._heal_task: Optional[asyncio.Task] = None
        self._idle_task: Optional[asyncio.Task] = None
        self._ctrl_lock = asyncio.Lock()
        self._proc_tail: list[str] = []

    # ---------------------------------------------------------------- meta
    def meta(self) -> dict[str, Any]:
        return {"codec": "h264", "width": self.width, "height": self.height, "profile": self.profile,
                "fps": parse_profile(self.b.profiles[self.profile])[1], "seq0": 0}


# ══════════════════════════════════════════════════════════════════ 会话 / 后端
class ScrcpySession(SessionControls):
    """一条 #34 WS 对应的会话:``meta`` / ``frames()`` / ``control(msg)`` / ``close()``(routes_ext2 的 StreamBackend 协议)。"""

    def __init__(self, backend: "ScrcpyBackend", channel: _Channel, sub: _Sub) -> None:
        self._b = backend
        self._ch = channel
        self._sub = sub
        self.meta = channel.meta()


class ScrcpyBackend(ScreenSubscriptions):
    """``agent.stream_backend`` 的真机实现(替换原 ``AdbScreenBackend``)。

    接口:``open(account_id, *, profile) -> ScrcpySession``、``restart(account_id)``(#101 / H07 同一实现)、
    ``capture_png(account_id)``(#33 企点截图,经适配器、走总线)、``inject(account_id, msg)``(#35 REST 兜底)、``aclose()``。
    """

    async def open(self, account_id: str, *, profile: str) -> ScrcpySession:
        if profile not in self.profiles:
            raise ScrcpyError(f"未知档位 {profile!r}")
        lock = self._open_locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            ch = self.channels.get(account_id)
            if ch is None or ch.closed:
                serial, port = self._target_of(account_id)
                ch = _Channel(self, account_id, serial, port, profile)
                await ch.start()
                self.channels[account_id] = ch
            elif self._rank(self.profiles[profile]) > self._rank(self.profiles[ch.profile]):
                if not await ch.restart(notify=True, profile=profile, why="upgrade"):
                    raise ScrcpyError("画面流按新档位重拉失败")
            sub = _Sub()
            ch.attach(sub)
            return ScrcpySession(self, ch, sub)
