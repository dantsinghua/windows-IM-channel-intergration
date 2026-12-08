"""A display session on the single, deployment-owned Android device."""
import asyncio
import json
import math
import secrets
import struct
from pathlib import Path

from controls import encode_key, encode_scroll, encode_text, encode_touch

ADB_HOST = "127.0.0.1"
ADB_PORT = 16000
SERIAL = "127.0.0.1:16001"
ADB = ("/usr/bin/adb", "-H", ADB_HOST, "-P", str(ADB_PORT), "-s", SERIAL)
ROOT = Path(__file__).resolve().parent
JAR = "/data/local/tmp/qtrade-web-scrcpy-4.1.jar"
KEYS = {"Back": 4, "Home": 3, "Recents": 187, "Enter": 66, "Backspace": 67, "Tab": 61,
        "Delete": 112, "ArrowLeft": 21, "ArrowUp": 19, "ArrowRight": 22, "ArrowDown": 20}
SESSION, CONFIG, KEYFRAME = 1 << 63, 1 << 62, 1 << 61


class DeviceUnavailable(Exception):
    pass


async def request(reader, writer, service):
    data = service.encode("ascii")
    writer.write(f"{len(data):04x}".encode() + data)
    await writer.drain()
    if await reader.readexactly(4) != b"OKAY":
        raise DeviceUnavailable("Android transport unavailable")


async def device_socket(service=None):
    reader, writer = await asyncio.open_connection(ADB_HOST, ADB_PORT)
    try:
        await request(reader, writer, "host:transport:" + SERIAL)
        if service:
            await request(reader, writer, service)
        return reader, writer
    except BaseException:
        writer.close()
        raise


async def adb(*args):
    return await asyncio.create_subprocess_exec(*ADB, *args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL)


async def finish(proc):
    if proc and proc.returncode is None:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), 2)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass


def point(value, size):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("coordinate")
    return min(size - 1, round(value * (size - 1)))


def input_bytes(message, width, height):
    if not isinstance(message, dict):
        raise ValueError("message")
    action = message.get("action")
    kind = message.get("type")
    if kind == "touch" and set(message) == {"type", "action", "x", "y", "pointer"}:
        pointer = message["pointer"]
        if action not in ("down", "up", "move") or type(pointer) is not int or not 0 <= pointer < 10:
            raise ValueError("touch")
        return [encode_touch(action, pointer, point(message["x"],width), point(message["y"],height), width, height)]
    if kind == "scroll" and set(message) == {"type", "x", "y", "dx", "dy"}:
        dx, dy = message["dx"], message["dy"]
        if not all(type(n) in (int, float) and math.isfinite(n) and abs(n) <= 16 for n in (dx,dy)):
            raise ValueError("scroll")
        return [encode_scroll(point(message["x"],width), point(message["y"],height),width,height,-dx,-dy)]
    if kind == "key" and set(message) == {"type", "key"} and message["key"] in KEYS:
        code = KEYS[message["key"]]
        return [encode_key("down", code), encode_key("up", code)]
    if kind == "text" and set(message) == {"type","text"}:
        text = message["text"]
        if not isinstance(text, str) or not text or any(ord(c) < 32 or ord(c) == 127 for c in text):
            raise ValueError("text")
        data = text.encode("utf-8")
        if len(data) > 2048:
            raise ValueError("size")
        if text.isascii():
            return encode_text(text)
        # Android INJECT_TEXT cannot represent general Unicode. Paste only user-entered text.
        return [struct.pack(">BQBI", 9, 0, 1, len(data)) + data]
    raise ValueError("input")


class DeviceSession:
    def __init__(self):
        self.writers = []
        self.proc = None
        self.width = self.height = 0
        self.ctrl = None
        self.contact = set()

    async def open(self):
        # Fail closed when the dedicated ADB server or fixed serial is absent.
        _, probe = await device_socket()
        probe.close()
        push = await adb("push", str(ROOT / "scrcpy-server"), JAR)
        try:
            if await asyncio.wait_for(push.wait(), 15):
                raise DeviceUnavailable("screen component unavailable")
        finally:
            await finish(push)
        scid = f"{secrets.randbelow(0x7ffffffe) + 1:08x}"
        service = "localabstract:scrcpy_" + scid
        self.proc = await adb("shell", "-tt", "CLASSPATH=" + JAR, "app_process", "/",
                              "com.genymobile.scrcpy.Server", "4.1", "scid=" + scid,
                              "tunnel_forward=true", "video=true", "audio=false", "control=true",
                              "video_codec=h264", "max_size=1280", "max_fps=30", "video_bit_rate=3000000",
                              "send_device_meta=false", "send_stream_meta=true", "send_frame_meta=true",
                              "clipboard_autosync=false", "cleanup=false")
        for _ in range(60):
            if self.proc.returncode is not None:
                raise DeviceUnavailable("display exited")
            try:
                self.video, v = await device_socket(service)
            except (DeviceUnavailable, ConnectionError, asyncio.IncompleteReadError):
                await asyncio.sleep(.1)
                continue
            self.writers.append(v)
            break
        else:
            raise DeviceUnavailable("display did not connect")
        if await self.video.readexactly(1) != b"\x00":
            raise DeviceUnavailable("display did not start")
        self.control_reader, self.ctrl = await device_socket(service)
        self.writers.append(self.ctrl)
        if await self.video.readexactly(4) != b"h264":
            raise DeviceUnavailable("video codec unavailable")

    async def send_video(self, ws):
        config = b""
        while True:
            hdr = await self.video.readexactly(12)
            flags, size = struct.unpack(">QI",hdr)
            if flags & SESSION:
                _, self.width, self.height = struct.unpack(">III",hdr)
                if not 0 < self.width <= 4096 or not 0 < self.height <= 4096:
                    raise DeviceUnavailable("invalid video size")
                config = b""
                await ws.send(json.dumps({"width": self.width, "height": self.height}))
                continue
            if not 0 < size <= 8 * 1024 * 1024:
                raise DeviceUnavailable("invalid frame")
            data = await self.video.readexactly(size)
            if flags & CONFIG:
                config = data
                continue
            is_key = bool(flags & KEYFRAME)
            payload = struct.pack(">BQ",is_key,flags & (KEYFRAME - 1)) + (config if is_key else b"") + data
            await asyncio.wait_for(ws.send(payload), 5)

    async def receive_input(self, ws):
        async for msg in ws:
            try:
                if not self.width or not isinstance(msg,str):
                    raise ValueError("before stream ready")
                event = json.loads(msg)
                packets = input_bytes(event, self.width, self.height)
                if event["type"] == "touch":
                    key = event["pointer"]
                    if event["action"] == "down":
                        if key in self.contact:
                            raise ValueError("repeated touch")
                        self.contact.add(key)
                    elif key not in self.contact:
                        raise ValueError("unpaired touch")
                    elif event["action"] == "up":
                        self.contact.remove(key)
                for packet in packets:
                    self.ctrl.write(packet)
                await self.ctrl.drain()
            except (TypeError, ValueError, OverflowError):
                await ws.close(1008,"Invalid input")
                return

    async def monitor_control(self):
        while await self.control_reader.read(256):
            pass

    async def close(self):
        for writer in self.writers:
            writer.close()
        await finish(self.proc)
