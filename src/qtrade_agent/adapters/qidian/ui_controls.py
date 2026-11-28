from __future__ import annotations
import base64
import re
import uuid
import xml.etree.ElementTree as ET
from typing import Optional, Any
from ...bus.native_guard import require_native_permission
from ..base import Account
from .ui_profile import Profile, _SEQ_RE, log, Node, find_node, parse_ui_xml, pick_profile
from .writers import check_writer, drain
import asyncio
from dataclasses import dataclass, field

ADB_PORT_BASE = 16000                       # 00 §3 段基址(runtime.PORT_BASE['adb'] 同值,此处只读不改)

_FOCUS_RE = re.compile(r"mCurrentFocus=Window\{[^}]*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)")
_TOP_TEXT_RE = re.compile(r'\btext=(?:"([^"]*)"|(\S+))')

#: 控件树落点(02 §2.2.4 E-19 / 05 §7:``uiautomator dump`` 落 ``/data/local/tmp``,停号时随临时数据一并清掉)。
#: 🔴 2026-10-10 真机(redroid11_x86_64,adb 1.0.41 非 tty 会话):``uiautomator dump /dev/tty`` **只回一行
#: 「UI hierchary dumped to: /dev/tty」、XML 根本不进 stdout**,解析恒为空 ⇒ 登录界面永远「准备不好」。
#: 改为先落文件再 ``cat``,与 2026-09-19 参考实现在同款 redroid 上的实跑路径一致。
UI_DUMP_PATH = "/data/local/tmp/qtrade-ui-{nonce}.xml"
UI_DUMP_CMD = f"uiautomator dump {UI_DUMP_PATH} >/dev/null && test -s {UI_DUMP_PATH} && cat {UI_DUMP_PATH}"


def serial_of(account_id: str) -> str:
    """``qdNN`` → ``127.0.0.1:160NN``(02 §2.2.4 端口按序号推导,不查表)。"""
    m = _SEQ_RE.search(account_id or "")
    if not m:
        raise ValueError(f"账号 id {account_id!r} 里没有序号,推不出 adb serial")
    return f"127.0.0.1:{ADB_PORT_BASE + int(m.group(1))}"

# ---------------------------------------------------------------------------- 结果
@dataclass(frozen=True)
class LoginOutcome:
    """``result`` 逐字对齐 ``accounts.LoginFn`` 的判定分支(05 §2.1.1 ⑪)。

    ``running`` / ``bad_credential`` / ``WAIT_SMS|WAIT_CAPTCHA|WAIT_DEVICE_CONFIRM|WAIT_PASSWORD`` /
    ``None``(未判定 ⇒ ``AccountService`` 回 ``login_required(WAIT_PASSWORD)`` 等人)。
    """
    result: Optional[str]
    reason: str = ""
    self_uid: Optional[str] = None
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SendOutcome:
    ok: bool
    reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

def _postlogin_activity_visible(raw: str, component: str, p: Profile) -> bool:
    """真机结构判据：前台 Activity 内，同一可见 QQTabHost 下的会话列表、标题和 tabs。

    只解析类名、资源 ID、可见 flags/层级，不从“消息”等文本推断登录，也不跨 Activity 拼节点。
    """
    headers = list(re.finditer(r"(?m)^[ \t]*ACTIVITY[ \t]+(\S+)[^\n]*$", raw))
    required = {
        ("android.widget.RelativeLayout", "app:id/conversation_activity_title"): "title",
        ("com.tencent.widget.OlympicListView", "app:id/recent_chat_list"): "list",
        ("com.tencent.mobileqq.widget.QQTabWidget", "android:id/tabs"): "tabs",
    }
    blocked_ids = {str(p.anchor(key).get("id", "")).replace(p.package + ":id/", "app:id/")
                   for key in ("agree_button", "login_account", "login_password", "relogin_button")}
    blocked_ids.discard("")
    for index, header in enumerate(headers):
        if header[1] != component:
            continue
        section = raw[header.end():headers[index + 1].start() if index + 1 < len(headers) else len(raw)]
        if re.search(r"\bmResumed=false\b|\bmStopped=true\b|\bmFinished=true\b", section):
            continue
        hierarchy_indent: Optional[int] = None
        ancestors: list[tuple[int, bool, Optional[set[str]]]] = []
        hosts: list[set[str]] = []
        login_visible = False
        for line in section.splitlines():
            indent = len(line) - len(line.lstrip())
            if line.strip() == "View Hierarchy:":
                hierarchy_indent = indent
                ancestors = []
                continue
            if hierarchy_indent is None:
                continue
            if line.strip() and indent <= hierarchy_indent:
                hierarchy_indent = None
                ancestors = []
                continue
            node = re.match(r"\s*([A-Za-z0-9_.$]+)\{\S+\s+([VIG][A-Za-z.]{8})\s", line)
            if node is None:
                continue
            while ancestors and ancestors[-1][0] >= indent:
                ancestors.pop()
            visible = node[2][0] == "V" and (not ancestors or ancestors[-1][1])
            host = ancestors[-1][2] if ancestors and visible else None
            ids = set(re.findall(r"\b(?:app|android|" + re.escape(p.package) + r"):id/[A-Za-z0-9_]+", line))
            ids = {rid.replace(p.package + ":id/", "app:id/") for rid in ids}
            if visible:
                login_visible |= bool(ids & blocked_ids)
                if node[1] == "com.tencent.mobileqq.widget.QQTabHost" and "android:id/tabhost" in ids:
                    host = set()
                    hosts.append(host)
                if host is not None:
                    for (cls, rid), key in required.items():
                        if node[1] == cls and rid in ids:
                            host.add(key)
            ancestors.append((indent, visible, host))
        if not login_visible and any(host == {"title", "list", "tabs"} for host in hosts):
            return True
    return False

class QidianControls:
    # ------------------------------------------------------------------ adb 原语
    async def _shell(self, acct: Account, cmd: str) -> str:
        check_writer()
        device = serial_of(acct.id)
        if cmd.startswith(("am ", "ime enable ", "ime set ", "input ")):
            async with self.writers.writing(device):
                return await drain(self._adb.shell(device, cmd))
        return await self._adb.shell(device, cmd)

    async def _dump_xml(self, acct: Account, *, read_only: bool = False) -> str:
        """只读取本次独占文件；dump 未产出时不接受旧树，也不与其它调用共享落点。"""
        nonce = uuid.uuid4().hex
        path = UI_DUMP_PATH.format(nonce=nonce)
        cmd = (UI_DUMP_CMD.format(nonce=nonce)
               + f'; qtrade_ui_status=$?; rm -f {path}; exit "$qtrade_ui_status"')
        return await (self._read_shell(acct, cmd) if read_only else self._shell(acct, cmd))

    async def _dump(self, acct: Account, p: Profile) -> list[Node]:
        """控件树。空读/解析失败按 ``timeouts.dump_retries`` 重试;仍不行 ⇒ ``ValueError``(调用方不盲点)。"""
        retries = max(1, int(p.timeout("dump_retries", 3)))
        last = "未执行"
        for i in range(retries):
            try:
                nodes = parse_ui_xml(await self._dump_xml(acct))
                if nodes:
                    return nodes
                last = "控件树为空"
            except (ValueError, ET.ParseError) as e:
                last = str(e)
            await self._sleep(p.timeout("ui_settle_s", 0.5) * (i + 1))
        raise ValueError(f"uiautomator dump 不可用:{last}")

    async def _foreground(self, acct: Account) -> tuple[str, str]:
        """前台 ``(package, activity)``;取不到回 ``("","")``。"""
        m = _FOCUS_RE.search(await self._shell(acct, "dumpsys window"))
        return (m.group(1), m.group(2)) if m else ("", "")

    async def _top_texts(self, acct: Account) -> list[str]:
        """``dumpsys activity top`` 里的 ``text=…``。控件树被常驻动画卡住时的第二个标题来源(只读文本,不产坐标)。"""
        raw = await self._shell(acct, "dumpsys activity top")
        return [a or b for a, b in _TOP_TEXT_RE.findall(raw) if (a or b)]

    async def _tap(self, acct: Account, x: int, y: int, p: Profile) -> None:
        await self._shell(acct, f"input tap {x} {y}")
        await self._sleep(p.timeout("ui_settle_s", 0.5))

    async def _tap_anchor(self, acct: Account, p: Profile, name: str, nodes: Optional[list[Node]] = None) -> bool:
        """按锚点点击:坐标只从控件树 ``bounds`` 来;找不到且没开坐标兜底 ⇒ 返回 False(不盲点)。"""
        if nodes is None:
            nodes = await self._optional_nodes(acct, p)
        n = find_node(nodes, p.anchor(name))
        if n is not None:
            x, y = n.center
            if name == 'chat_send':
                require_native_permission()
            await self._tap(acct, x, y, p)
            return True
        xy = p.coord(name)
        if xy is not None:
            log.warning("锚点 %s 控件未命中,按 profile 显式开启的坐标兜底点击 %s", name, xy)
            if name == 'chat_send':
                require_native_permission()
            await self._tap(acct, xy[0], xy[1], p)
            return True
        return False

    async def ensure_ime(self, acct: Account, p: Profile) -> bool:
        """05 §2.1.1 ⑥ 的「ADBKeyboard 设为默认输入法」。中文/换行只能走它(参考实现坑3)。"""
        if not p.ime:
            return False
        if p.ime not in await self._shell(acct, "ime list -s"):
            await self._shell(acct, f"ime enable {p.ime}")
        await self._shell(acct, f"ime set {p.ime}")
        await self._sleep(p.timeout("ui_settle_s", 0.5))
        return p.ime in await self._shell(acct, "settings get secure default_input_method")

    async def _input_text(self, acct: Account, p: Profile, text: str) -> None:
        """ADBKeyboard ``ADB_INPUT_B64``:文本走 base64,**不经 shell 转义** ⇒ 中文/换行/引号/表情占位都原样送达。"""
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        await self._shell(acct, f"am broadcast -a ADB_INPUT_B64 --es msg {b64}")
        await self._sleep(p.timeout("ui_settle_s", 0.5))

    async def _clear_text(self, acct: Account, p: Profile) -> None:
        await self._shell(acct, "am broadcast -a ADB_CLEAR_TEXT")
        await self._sleep(p.timeout("ui_settle_s", 0.5))

    async def _read_input(self, acct: Account, p: Profile) -> Optional[str]:
        try:
            nodes = await self._dump(acct, p)
        except ValueError:
            return None
        n = find_node(nodes, p.anchor("chat_input"))
        return n.text if n is not None else None
    async def _optional_nodes(self, acct, p):
        try:
            return await self._dump(acct, p)
        except ValueError:
            return []

    async def _read_shell(self, acct: Account, cmd: str) -> str:
        """只读观察使用可取消 CLI，并检查 Android 命令退出码。"""
        result = await asyncio.wait_for(self._adb.shell_result(serial_of(acct.id), cmd, timeout_s=5), 5)
        if result.returncode != 0:
            raise RuntimeError("Android 只读命令未完成")
        return result.output

    async def _launch(self, acct: Account, p: Profile) -> None:
        await self._shell(acct, f"am start -n {p.package}/{p.splash_activity}")
        await self._sleep(p.timeout("launch_s", 3.0))

    async def _login_verdict(self, acct: Account, p: Profile, *, once: bool = False) -> Optional[LoginOutcome]:
        """⑪ 每 ``poll_interval_s`` 一轮、上限 ``login_s``:主界面 / 验证页 / 错误 toast 三类。超时回 ``None``。"""
        deadline = self._clock() + int(p.timeout("login_s", 90.0) * 1000)
        interval = p.timeout("poll_interval_s", 1.0)
        while True:
            nodes = await self._optional_nodes(acct, p)
            blob = "\n".join(n.text + "\u0000" + n.desc for n in nodes)
            for code, key in (("WAIT_SMS", "sms"), ("WAIT_CAPTCHA", "captcha"), ("WAIT_DEVICE_CONFIRM", "device_confirm")):
                if any(w in blob for w in p.markers.get(key, [])):                 # b) 交人处理,不硬闯
                    return LoginOutcome(code, reason=f"marker:{key}")
            if any(w in blob for w in p.markers.get("bad_credential", [])):         # c) 错误 toast
                return LoginOutcome("bad_credential", reason="marker:bad_credential")
            if find_node(nodes, p.anchor("main_marker")) is not None:               # a) 会话列表主界面
                uid = await self.discover_self_uid(acct, p)
                return LoginOutcome("running", self_uid=uid, evidence={"self_uid_found": uid is not None})
            if once or self._clock() >= deadline:
                return None
            await self._sleep(interval)
