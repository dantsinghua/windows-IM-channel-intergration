"""Static scrcpy 4.1 input codecs from QTrade screen_scrcpy."""
import struct

MSG_INJECT_KEYCODE = 0

MSG_INJECT_TEXT = 1

MSG_INJECT_TOUCH = 2

MSG_INJECT_SCROLL = 3

KEY_ACTIONS = {"down": 0, "up": 1}

TOUCH_ACTIONS = {"down": 0, "up": 1, "move": 2}

BUTTON_PRIMARY = 1

TEXT_CHUNK_MAX = 300

SCROLL_RANGE = 16.0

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
