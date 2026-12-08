"""Offline UI navigation tests for Qidian's direct private-chat search result."""
import base64
from dataclasses import replace
from functools import wraps
import re
import shlex
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from qtrade_agent.adapters.qidian.ui import QidianUi


PACKAGE = "com.tencent.qidian"
MOBILE = "com.tencent.mobileqq.activity."
TARGET = "987654321"
OTHER = "987654322"
TITLE = "相同昵称"
DRAFT = "离线样例"
ORIGIN = "网页由 www.qtrade.com.cn 提供"
ACTIVITY = {
    "home": MOBILE + "SplashActivity",
    "search": "com.tencent.mobileqq.search.activity.GroupSearchActivity",
    "chat": MOBILE + "ChatActivity",
    "settings": MOBILE + "ChatSettingActivity",
    "web": MOBILE + "QidianCustomProfileCardActivity",
    "standard": "com.tencent.qidian.card.QdCqqStandardCardActivity",
}


def node(parent, cls, *, rid="", text="", desc="", x=10, button=False):
    return ET.SubElement(parent, "node", {
        "class": cls if "." in cls else "android.widget." + cls,
        "package": PACKAGE, "resource-id": f"{PACKAGE}:id/{rid}" if rid else "",
        "text": text, "content-desc": desc, "bounds": f"[{x},10][{x + 20},30]",
        "clickable": str(button).lower(),
    })


def record_navigation(adb, cmd, purpose):
    if not hasattr(adb, "_native_navigation"):
        adb._native_navigation = {}
    adb._native_navigation[len(adb.cmds)] = purpose
    adb.cmds.append(cmd)


def navigation_commands(adb, *, searches, proofs, focus=False):
    """Check every new gesture, leaving the legacy navigation sequence available."""
    classified = getattr(adb, "_native_navigation", {})
    labels = list(classified.values())
    assert labels.count("search_editor") == searches
    assert [label for label in labels if label != "search_editor"] == [
        "open_settings", "open_profile", "back_settings", "back_chat",
    ] * proofs
    commands = [cmd for i, cmd in enumerate(adb.cmds) if i not in classified]
    if focus:
        assert len([cmd for cmd in commands if cmd == "input tap 150 800"]) == 1
        commands.remove("input tap 150 800")
    return commands


def navigation_taps(adb, **expected):
    return [cmd for cmd in navigation_commands(adb, **expected) if cmd.startswith("input tap ")]


async def conditional_device_tap(adb, serial, command, timeout_s):
    """Evaluate the supported device-shell operation against this fake's current window."""
    outer = shlex.split(command)
    assert timeout_s == 3 and outer[:4] == ["timeout", "2", "sh", "-c"] and len(outer) == 5
    read_focus, separator, guard = outer[4].partition("; ")
    assert separator and read_focus == "qtrade_focus=$(dumpsys window | sed -n 's/^[[:space:]]*mCurrentFocus=//p')"
    tokens = shlex.split(guard)
    assert tokens[:4] == ["if", "[", "$qtrade_focus", "!="]
    assert tokens[5:14] == ["];", "then", "echo", "QTRADE_FOCUS_CHANGED;", "exit", "42;", "fi;", "input", "tap"]
    assert len(tokens) == 19 and tokens[16:] == ["&&", "echo", "QTRADE_TAP_OK"]
    assert tokens[14].isdecimal() and tokens[15].isdecimal()
    windows = getattr(adb, "focus_at_tap", None)
    if windows is None:
        windows = await adb.shell(serial, "dumpsys window")
    adb.conditional_attempts = getattr(adb, "conditional_attempts", 0) + 1
    focused = "\n".join(m[1] for line in windows.splitlines()
                        if (m := re.match(r"^\s*mCurrentFocus=(.*)$", line)))
    if focused != tokens[4]:
        return SimpleNamespace(returncode=42, output="QTRADE_FOCUS_CHANGED")
    await adb.shell(serial, f"input tap {tokens[14]} {tokens[15]}")
    if getattr(adb, "lose_tap_reply", False):
        return SimpleNamespace(returncode=124, output="")
    return SimpleNamespace(returncode=0, output="QTRADE_TAP_OK")


def native_search_fixture(adb, cmd):
    """Expose the native search editor before submission in older stateful fakes."""
    if adb.stage != getattr(adb, "_previous_native_stage", None):
        adb._submitted_native_query = False
    adb._previous_native_stage = adb.stage
    if adb.stage == "search":
        if cmd.startswith("am broadcast -a ADB_INPUT_B64"):
            adb._submitted_native_query = True
        if cmd == "dumpsys window":
            adb.cmds.append(cmd)
            return f"mCurrentFocus=Window{{abc1 u0 {PACKAGE}/{ACTIVITY['search']}}}"
        if cmd.startswith("uiautomator dump") and not getattr(adb, "_submitted_native_query", False):
            adb.cmds.append(cmd)
            root = ET.Element("hierarchy")
            node(root, "EditText", rid="et_search_keyword", text=adb.query, x=676, button=True)
            return ET.tostring(root, encoding="unicode")
        if cmd == "input tap 686 20":
            record_navigation(adb, cmd, "search_editor")
            return ""
    if adb.stage == "card" and cmd == "dumpsys window":
        adb.cmds.append(cmd)
        return f"mCurrentFocus=Window{{abc2 u0 {PACKAGE}/{ACTIVITY['standard']}}}"
    return None


def native_profile_pages(shell):
    """Extend the stateful legacy device with the native controls of its selected contact."""
    @wraps(shell)
    async def dispatch(adb, serial, cmd):
        page = getattr(adb, "_profile_page", "")
        retained = adb.stage == "retained_chat" and getattr(adb, "retained_peer_uid", None)
        chat = adb.stage == "chat" or retained
        if page and cmd == "dumpsys window":
            adb.cmds.append(cmd)
            token = "abc3" if page == "settings" else "abc4"
            return f"mCurrentFocus=Window{{{token} u0 {PACKAGE}/{ACTIVITY[page]}}}"
        if page and cmd.startswith("uiautomator dump"):
            adb.cmds.append(cmd)
            root = ET.Element("hierarchy")
            if page == "settings":
                node(root, "RelativeLayout", rid="friendInfoCard", x=620, button=True)
            elif adb._profile_number:
                node(root, "TextView", rid="cqq_qq_num", text="QQ " + adb._profile_number)
            return ET.tostring(root, encoding="unicode")
        if page and cmd == "input keyevent 4":
            record_navigation(adb, cmd, "back_settings" if page == "standard" else "back_chat")
            adb._profile_page = "settings" if page == "standard" else ""
            return ""
        if page == "settings" and cmd == "input tap 630 20":
            record_navigation(adb, cmd, "open_profile")
            adb._profile_page = "standard"
            return ""
        if chat and cmd == "input tap 660 20":
            record_navigation(adb, cmd, "open_settings")
            adb._profile_page = "settings"
            return ""
        result = await shell(adb, serial, cmd)
        if not cmd.startswith("uiautomator dump") or not (adb.stage == "card" or chat):
            return result
        start = result.find("<hierarchy")
        end = result.rfind("</hierarchy>")
        if start < 0 or end < 0:
            return result
        root = ET.fromstring(result[start:end + len("</hierarchy>")])
        if adb.stage == "card":
            numbers = [n.get("text", "") for n in root.iter("node")
                       if n.get("resource-id") == f"{PACKAGE}:id/account_uin"]
            adb._selected_number = numbers[0] if len(numbers) == 1 and numbers[0].isascii() and numbers[0].isdigit() else ""
            if adb._selected_number:
                node(root, "TextView", rid="cqq_qq_num", text="QQ " + adb._selected_number)
        else:
            node(root, "ListView", rid="listView1")
            node(root, "ImageView", rid="ivTitleBtnRightImage", desc="聊天设置", x=650, button=True)
            number = retained or getattr(adb, "peer_uid", None)
            if number is None:
                number = getattr(adb, "_selected_number", getattr(adb, "card_uid", ""))
            if getattr(adb, "body", "") and getattr(adb, "after_input_uid", None) is not None:
                number = adb.after_input_uid
            adb._profile_number = number
        return ET.tostring(root, encoding="unicode")
    return dispatch


def web_profile(root, header, origin, *, origin_in_web=False):
    """Native browser chrome and the header/body/footer order from the observed card."""
    viewport = node(root, "FrameLayout", rid="fullscreen_webview_content")
    wrapper = node(viewport, "RelativeLayout", rid="webview_wrapper")
    frame = node(wrapper, "FrameLayout", rid="webview")
    document = node(node(frame, "android.webkit.WebView"), "android.webkit.WebView")
    view = "android.view.View"
    page = node(node(node(document, view), view), view)
    body = node(page, view)
    section = node(body, view)
    node(node(section, view), "Image", text="资料头像")
    info = node(section, view)
    node(info, "TextView", text=TITLE)
    node(info, "TextView", text=header)
    node(node(info, view), "ListView")
    details = node(node(node(body, view), view), view)
    node(details, "TextView", text="附加说明")
    node(details, "TextView", text=f"企点号：{TARGET}")
    node(node(page, view), "Button", text="发消息", button=True)
    tips = node(body if origin_in_web else viewport, "LinearLayout", rid="browser_tips")
    node(tips, "TextView", rid="browser_url", text=origin)


class PrivateDevice:
    """In-memory ADB. Only the fake search field, editor and send button accept inputs."""

    def __init__(self, *, card="web", first=TARGET, second=TARGET, origin=ORIGIN,
                 origin_in_web=False, replace_chat=False, start="home", landing="chat",
                 chat_activity=ACTIVITY["chat"], search_activity=ACTIVITY["search"], omit_editor=False):
        self.card = card
        self.accounts = (first, second)
        self.origin = origin
        self.origin_in_web = origin_in_web
        self.replace_chat = replace_chat
        self.page = start
        self.landing = landing
        self.chat_activity = chat_activity
        self.search_activity = search_activity
        self.omit_editor = omit_editor
        self.launches = 0
        self.chat_token = "aaa1"
        self.query = ""
        self.draft = ""
        self.events = []
        self.visits = 0

    def dump(self):
        root = ET.Element("hierarchy")
        if self.page == "home":
            node(root, "EditText", rid="et_search_keyword", x=50, button=True)
        elif self.page == "search":
            node(root, "EditText", rid="et_search_keyword", x=50, button=True)
            if self.query == TARGET:
                result = node(root, "RelativeLayout", rid="item1", x=100, button=True)
                node(result, "TextView", rid="title", text=TITLE, x=100)
        elif self.page == "chat":
            node(root, "TextView", rid="title", text=TITLE)
            node(root, "ListView", rid="listView1")
            node(root, "ImageView", rid="ivTitleBtnRightImage", desc="聊天设置", x=150, button=True)
            if not self.omit_editor:
                node(root, "EditText", rid="qdui_aio_inputbar_edittext", text=self.draft, x=200)
            node(root, "Button", rid="qdui_aio_inputbar_send_btn", text="发送", x=250, button=True)
        elif self.page == "settings":
            node(root, "RelativeLayout", rid="friendInfoCard", x=300, button=True)
        elif self.page in {"web", "standard"}:
            account = self.accounts[max(self.visits - 1, 0)]
            if self.page == "web":
                web_profile(root, f"企点号：{account}", self.origin, origin_in_web=self.origin_in_web)
            else:
                node(root, "TextView", rid="cqq_qq_num", text=f"QQ {account}")
                node(root, "TextView", text=f"QQ {TARGET}")
                node(root, "Button", text="发消息", x=360, button=True)
        return ET.tostring(root, encoding="unicode")

    async def shell(self, _serial, cmd):
        if cmd == "dumpsys window":
            token = self.chat_token if self.page == "chat" else "bbb" + str(list(ACTIVITY).index(self.page))
            activity = {"chat": self.chat_activity, "search": self.search_activity}.get(self.page, ACTIVITY[self.page])
            return f"mCurrentFocus=Window{{{token} u0 {PACKAGE}/{activity}}}"
        if "uiautomator dump" in cmd:
            return self.dump()
        if cmd.startswith("ime ") or cmd == "settings get secure default_input_method":
            return "com.android.adbkeyboard/.AdbIME"
        if cmd.startswith("am start -n "):
            self.launches += 1
            self.page = "home"
        elif cmd.startswith("input tap "):
            self.tap(int(cmd.split()[2]))
        elif cmd == "input keyevent 4":
            assert self.page in {"web", "standard", "settings"}
            self.page = "chat" if self.page == "settings" else "settings"
            self.events.append("back:" + self.page)
            if self.replace_chat and self.page == "chat":
                self.chat_token = "ccc3"
        elif cmd == "am broadcast -a ADB_CLEAR_TEXT":
            assert self.page in {"search", "chat"}
            if self.page == "chat" and self.draft:
                self.draft = ""
                self.events.append("clear")
        elif cmd.startswith("am broadcast -a ADB_INPUT_B64 --es msg "):
            value = base64.b64decode(cmd.split()[-1]).decode()
            if self.page == "search":
                self.query = value
            else:
                assert self.page == "chat"
                self.draft = value
                self.events.append("draft")
        else:
            raise AssertionError("unexpected fake ADB command")
        return ""

    async def shell_result(self, serial, cmd, *, timeout_s):
        return await conditional_device_tap(self, serial, cmd, timeout_s)

    def tap(self, x):
        target = (self.page, x)
        if target == ("home", 60):
            self.page = "search"
        elif target == ("search", 60):
            self.events.append("search_focus")
        elif target == ("search", 110):
            self.page = self.landing
        elif target == ("standard", 370):
            self.page = "chat"
            self.entered_from_card = True
        elif target == ("chat", 160):
            self.page = "settings"
        elif target == ("settings", 310):
            self.visits += 1
            self.page = self.card
            self.events.append("card")
        elif target == ("chat", 210):
            self.events.append("focus")
        elif target == ("chat", 260):
            self.events.append("send")
        else:
            raise AssertionError("unexpected fake UI tap")


async def send_with(device, *, coordinate_fallback=False):
    async def no_delay(_):
        pass

    ui = QidianUi(adb=device, sleep=no_delay)
    if coordinate_fallback:
        ui.profiles["default"] = replace(ui.profiles["default"], coord_fallback={
            "enabled": True, "taps": {"chat_input": "210 20", "chat_send": "260 20"},
        })
    return await ui.send(SimpleNamespace(id="qd01", app_version=None), TARGET, DRAFT)


def install_static_navigation(adb, *, peer_uid=None):
    """Play stored editor/card contents with native focus and navigation between pages."""
    snapshots = []
    for raw in adb.dumps:
        start, end = raw.find("<hierarchy"), raw.rfind("</hierarchy>")
        if start >= 0 and end >= 0:
            snapshots.extend(ET.fromstring(raw[start:end + len("</hierarchy>")]).iter("node"))
    by_id = {}
    for element in snapshots:
        by_id.setdefault(element.get("resource-id", "").rsplit("/", 1)[-1], []).append(element)
    on_search = "item1" in by_id
    card_numbers = [node.get("text", "") for node in by_id.get("account_uin", [])]
    number = card_numbers[0] if on_search else peer_uid
    assert number and number.isascii() and number.isdigit()
    editor_samples = [n.get("text", "") for n in by_id.get("input", []) if n.get("text")]

    class ScriptedDevice(PrivateDevice):
        def __init__(self):
            super().__init__(start="home" if on_search else "chat", landing="standard", card="standard",
                             first=number, second=number)
            self.tap_map = {}

        def dump(self):
            root = ET.fromstring(super().dump())
            self.tap_map = {}
            if self.page == "search" and self.query:
                if not any(n.get("resource-id", "").endswith("/item1") for n in root.iter("node")):
                    node(root, "RelativeLayout", rid="item1", x=100, button=True)
            if self.page == "standard":
                node(root, "TextView", rid="account_uin", text=number)
            aliases = {"qdui_aio_inputbar_edittext": "input", "qdui_aio_inputbar_send_btn": "fun_btn"}
            for element in list(root.iter("node")):
                rid = element.get("resource-id", "").rsplit("/", 1)[-1]
                if self.page == "chat" and rid == "qdui_aio_inputbar_edittext" and self.draft and editor_samples:
                    element.set("text", editor_samples[0])
                if self.page == "search" and rid == "et_search_keyword":
                    continue
                originals = by_id.get(aliases.get(rid, rid), []) if rid else []
                if self.page == "standard" and element.get("text") == "发消息":
                    originals = [n for n in snapshots if n.get("text") in {"发消息", "发送消息"}]
                if not originals:
                    continue
                bounds = originals[0].get("bounds", "")
                parsed = [int(n) for n in re.findall(r"-?\d+", bounds)]
                fake = [int(n) for n in re.findall(r"-?\d+", element.get("bounds", ""))]
                if len(parsed) == len(fake) == 4:
                    self.tap_map[((parsed[0] + parsed[2]) // 2, (parsed[1] + parsed[3]) // 2)] = (
                        (fake[0] + fake[2]) // 2, (fake[1] + fake[3]) // 2,
                    )
                    element.set("bounds", bounds)
            return ET.tostring(root, encoding="unicode")

    device = ScriptedDevice()

    async def shell(serial, cmd):
        adb.cmds.append(cmd)
        if cmd.startswith("input tap "):
            position = tuple(map(int, cmd.split()[2:]))
            if position in device.tap_map:
                x, y = device.tap_map[position]
                cmd = f"input tap {x} {y}"
        return await device.shell(serial, cmd)

    adb.shell = shell


@pytest.mark.parametrize("card", ["web", "standard"])
async def test_direct_result_verifies_profile_once_then_sends_without_reopening_card(card):
    device = PrivateDevice(card=card)
    assert (await send_with(device)).ok
    assert device.query == TARGET and device.draft == DRAFT
    assert device.events == [
        "search_focus", "card", "back:settings", "back:chat", "focus", "draft", "send",
    ]


@pytest.mark.parametrize("card", ["web", "standard"])
async def test_same_title_and_body_number_cannot_authorize_input(card):
    device = PrivateDevice(card=card, first=OTHER)
    assert not (await send_with(device)).ok
    assert device.visits == 1
    assert not {"focus", "draft", "send"}.intersection(device.events)


@pytest.mark.parametrize("changes", [
    {"origin": "网页由 www.qtrade.com.cn.invalid 提供"},
    {"origin_in_web": True},
    {"first": TARGET + "0"},
    {"replace_chat": True},
])
async def test_unverified_browser_header_or_return_window_blocks_input(changes):
    device = PrivateDevice(**changes)
    assert not (await send_with(device)).ok
    assert device.visits == 1
    assert not {"focus", "draft", "send"}.intersection(device.events)


async def test_later_card_number_is_not_consulted_after_the_chat_is_open():
    device = PrivateDevice(second=OTHER)
    assert (await send_with(device)).ok
    assert device.visits == 1
    assert device.events.count("send") == 1


@pytest.mark.parametrize("activity", [ACTIVITY["chat"], ACTIVITY["home"]])
async def test_proven_existing_private_conversation_skips_search(activity):
    device = PrivateDevice(start="chat", chat_activity=activity)
    assert (await send_with(device)).ok
    assert device.query == "" and device.launches == 0
    assert device.visits == 1 and device.events.count("send") == 1


async def test_search_can_still_enter_chat_via_standard_profile():
    device = PrivateDevice(landing="standard", card="standard")
    assert (await send_with(device)).ok
    assert device.query == TARGET and device.visits == 1
    assert device.events.count("send") == 1


async def test_search_box_on_wrong_activity_does_not_receive_account_number():
    device = PrivateDevice(search_activity=ACTIVITY["chat"])
    assert not (await send_with(device)).ok
    assert device.query == "" and device.visits == 0
    assert not {"focus", "draft", "send"}.intersection(device.events)


@pytest.mark.parametrize("coordinate_fallback", [False, True])
async def test_private_chat_requires_a_visible_editor_even_with_configured_coordinates(coordinate_fallback):
    device = PrivateDevice(omit_editor=True)
    result = await send_with(device, coordinate_fallback=coordinate_fallback)
    assert not result.ok and result.evidence["where"] == "before_input"
    assert device.visits == 0
    assert not {"focus", "draft", "send"}.intersection(device.events)


async def test_wrong_standard_search_card_cannot_open_chat_even_with_matching_body_number():
    device = PrivateDevice(landing="standard", first=OTHER)
    result = await send_with(device)
    assert not result.ok and result.reason == "card_identity_mismatch"
    assert device.page == "standard" and not getattr(device, "entered_from_card", False)
    assert device.visits == 0 and not {"focus", "draft", "send"}.intersection(device.events)


@pytest.mark.parametrize("window", [
    "mCurrentFocus=Window{aaa2 u0 " + PACKAGE + "/" + ACTIVITY["chat"] + "}",
    "mCurrentFocus=Window{aaa1 u0 " + PACKAGE + "/" + ACTIVITY["home"] + "}",
    "mCurrentFocus=Window{aaa1 u10 " + PACKAGE + "/" + ACTIVITY["chat"] + "}",
    "",
])
async def test_device_checks_full_window_on_last_tap(window):
    device = PrivateDevice()
    device.focus_at_tap = window
    result = await send_with(device)
    assert not result.ok and result.reason == "private_chat_changed"
    assert result.evidence["where"] == "before_send"
    assert device.conditional_attempts == 1 and device.visits == 1
    assert device.events.count("draft") == 1 and "send" not in device.events


async def test_strict_send_clears_a_directly_typed_draft_when_the_tap_is_refused(monkeypatch):
    monkeypatch.setattr(
        "qtrade_agent.adapters.qidian.ui_delivery.qidian_claim.current",
        lambda: SimpleNamespace(trace_id="t-draft"),
    )
    device = PrivateDevice(start="chat")
    device.focus_at_tap = "mCurrentFocus=Window{zzz9 u0 " + PACKAGE + "/" + ACTIVITY["home"] + "}"
    result = await send_with(device)
    assert not result.ok and result.reason == "private_chat_changed"
    assert device.draft == "" and "clear" in device.events and "send" not in device.events


async def test_lost_ack_after_tap_remains_unknown_without_retry():
    device = PrivateDevice()
    device.lose_tap_reply = True
    with pytest.raises(RuntimeError, match="qidian_native_tap_outcome_unknown"):
        await send_with(device)
    assert device.conditional_attempts == 1 and device.events.count("send") == 1
