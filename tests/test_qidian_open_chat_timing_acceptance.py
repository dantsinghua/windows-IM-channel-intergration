"""Independent nested timing acceptance; all Android operations use fake ADB."""
import base64
import shlex
from types import SimpleNamespace
import xml.etree.ElementTree as ET
import json
import logging

import pytest

from test_chain_timing import timings
from test_qidian_ui import acct
from qtrade_agent.adapters.qidian.ui import QidianUi


NAVIGATION = ["preflight", "launch", "prepare_home", "search_entry", "search_clear",
              "search_input", "search_results", "card_identity", "enter_chat"]


class TimingCardScreen:
    """Synthetic old private route with a stable chat window and independent profile reads."""
    package = "com.tencent.qidian"
    ime = "com.android.adbkeyboard/.AdbIME"
    activities = {
        "home": "com.tencent.mobileqq.activity.SplashActivity",
        "search": "com.tencent.mobileqq.search.activity.GroupSearchActivity",
        "card": "com.tencent.qidian.card.QdCqqStandardCardActivity",
        "chat": "com.tencent.mobileqq.activity.SplashActivity",
        "settings": "com.tencent.mobileqq.activity.ChatSettingActivity",
        "profile": "com.tencent.qidian.card.QdCqqStandardCardActivity",
    }

    def __init__(self, identity):
        self.page = "home"
        self.identity = identity
        self.draft = self.query = ""
        self.typed, self.taps, self.cmds = [], [], []
        self.now = 0

    async def sleep(self, delay):
        self.now += max(1, int(delay * 1000))

    def tree(self):
        root = ET.Element("hierarchy")
        def add(rid, y, text="", *, desc="", action=False, cls="TextView"):
            ET.SubElement(root, "node", {"resource-id": self.package + ":id/" + rid, "text": text,
                "content-desc": desc, "class": "android.widget." + cls, "clickable": str(action).lower(),
                "package": self.package, "bounds": f"[0,{y-5}][100,{y+5}]"})
        if self.page == "home":
            add("et_search_keyword", 10, action=True)
        elif self.page == "search":
            add("et_search_keyword", 20, self.query, cls="EditText", action=True)
            add("btn_cancel_search", 22, action=True)
            if self.query:
                add("item1", 30, action=True)
        elif self.page in ("card", "profile"):
            add("cqq_qq_num", 40, "QQ " + self.identity)
            add("ivTitleBtnLeft", 90, desc="返回", action=True)
            if self.page == "card":
                add("card_action", 42, "发消息", action=True)
                if self.query and self.query != self.identity:
                    add("unrelated_note", 44, "QQ " + self.query)
        elif self.page == "settings":
            add("ivTitleBtnLeft", 90, desc="返回", action=True)
            add("friendInfoCard", 55, action=True, cls="RelativeLayout")
        else:
            add("title", 60, "Synthetic contact")
            add("qdui_aio_inputbar", 62, cls="LinearLayout")
            add("listView1", 64, cls="ListView")
            add("ivTitleBtnRightImage", 66, desc="聊天设置", cls="ImageView", action=True)
            add("input", 68, self.draft, cls="EditText", action=True)
            if self.draft:
                add("qdui_aio_inputbar_send_btn", 70, "发送", action=True)
        return ET.tostring(root, encoding="unicode")

    def back(self):
        self.page = {"profile": "settings", "settings": "chat"}[self.page]
        self.taps.append("back")

    async def shell_result(self, serial, cmd, *, timeout_s):
        assert timeout_s == 3
        wrapper = shlex.split(cmd)
        assert wrapper[:4] == ["timeout", "2", "sh", "-c"]
        words = shlex.split(wrapper[4])
        offset = words.index("!=")
        assert words[offset - 1] == "$qtrade_focus"
        assert words[offset + 2:] == ["];","then","echo","QTRADE_FOCUS_CHANGED;","exit","42;","fi;",
                                       "input","tap","50","70","&&","echo","QTRADE_TAP_OK"]
        focus = (await self.shell(serial, "dumpsys window")).removeprefix("mCurrentFocus=")
        if focus != words[offset + 1]:
            return SimpleNamespace(returncode=42, output="QTRADE_FOCUS_CHANGED")
        assert self.draft
        self.taps.append("send")
        return SimpleNamespace(returncode=0, output="QTRADE_TAP_OK")

    async def shell(self, serial, cmd):
        self.cmds.append(cmd)
        if cmd == "ime list -s" or cmd == "settings get secure default_input_method":
            return self.ime
        if cmd.startswith("ime "):
            return ""
        if cmd == "dumpsys window":
            token = {"home":"a1","search":"b1","card":"c1","chat":"d1","settings":"e1","profile":"f1"}[self.page]
            return f"mCurrentFocus=Window{{{token} u0 {self.package}/{self.activities[self.page]}}}"
        if cmd.startswith("uiautomator dump "):
            return self.tree()
        if cmd == "dumpsys activity top":
            return ""
        if cmd.startswith("am start -n "):
            self.page = "home"
        elif cmd == "am broadcast -a ADB_CLEAR_TEXT":
            if self.page == "search":
                self.query = ""
            elif self.page == "chat":
                self.draft = ""
        elif cmd.startswith("am broadcast -a ADB_INPUT_B64 --es msg "):
            text = base64.b64decode(cmd.split()[-1]).decode()
            self.typed.append(text)
            if self.page == "search":
                self.query = text
            else:
                assert self.page == "chat"
                self.draft = text
        elif cmd == "input keyevent 4":
            self.back()
        elif cmd.startswith("input tap "):
            y = int(cmd.split()[-1])
            if y == 90:
                self.back()
            else:
                action, self.page = {10:("search","search"), 20:("search-focus","search"),
                    30:("result","card"), 42:("enter","chat"), 66:("settings","settings"),
                    55:("profile","profile"), 68:("focus","chat"), 70:("send","chat")}[y]
                self.taps.append(action)
        else:
            raise AssertionError("Unexpected synthetic device operation")
        return ""


def timing_rig(identity):
    adb = TimingCardScreen(identity)
    ui = QidianUi(adb=adb, clock=lambda: adb.now, sleep=adb.sleep)
    return ui, adb


def assert_nested(events, expected):
    parents = [(index, row) for index, row in enumerate(events) if row["stage"] == "qidian.open_chat"]
    assert [row["phase"] for _, row in parents] == ["start", "end"]
    children = [(index, row) for index, row in enumerate(events)
                if row["stage"].startswith("qidian.open_chat.")]
    assert [(row["stage"], row["phase"]) for _, row in children] == [
        ("qidian.open_chat." + stage, phase) for stage in expected for phase in ("start", "end")]
    assert all(parents[0][0] < index < parents[-1][0] for index, _ in children)
    assert all(0 <= row["elapsed_ms"] <= parents[-1][1]["elapsed_ms"]
               for _, row in children if row["phase"] == "end")
    assert all(row["account_id"] == "qd01" and row["status"] != "DELIVERED" for row in events)
    assert all(set(row) <= {"stage", "phase", "trace_id", "account_id", "status",
                            "elapsed_ms", "error_type", "outcome"} for row in events)
    assert all(row["outcome"] in {"matched", "navigate", "verified", "rejected"}
               and row["outcome"].isascii() for row in events if "outcome" in row)
    encoded = json.dumps(events, ensure_ascii=False)
    assert all(value not in encoded for value in ("10001", "99999", "张三", "华泰", "SYNTHETIC_NESTED_PRIVATE"))
    return [row for _, row in children if row["phase"] == "end"]


async def test_navigation_subspans_are_ordered_inside_the_original_parent_without_extra_ui_actions(caplog):
    caplog.set_level(logging.INFO, logger="qtrade.timing")
    ui, adb = timing_rig('10001')
    body = "SYNTHETIC_NESTED_PRIVATE"
    result = await ui.send(acct(), "10001", body)
    assert result.ok
    events = timings(caplog)
    children = assert_nested(events, NAVIGATION)
    assert children[0]["outcome"] == "navigate" and children[-2]["outcome"] == "verified"
    assert adb.typed == ['10001', body]
    assert adb.taps == ["search", "search-focus", "result", "enter", "settings", "profile", "back", "back", "focus",
                         "settings", "profile", "back", "back", "send"]
    assert not any("sqlite3" in cmd or "select" in cmd.lower() for cmd in adb.cmds)


@pytest.mark.parametrize("failure", ["identity_refusal", "preflight_exception"])
async def test_failed_open_chat_keeps_only_executed_prefix_and_never_inputs_or_sends_body(caplog, monkeypatch, failure):
    caplog.set_level(logging.INFO, logger="qtrade.timing")
    ui, adb = timing_rig('10001')
    body = "SYNTHETIC_NESTED_PRIVATE"
    if failure == "identity_refusal":
        adb.identity = '99999'
        result = await ui.send(acct(), "10001", body)
        assert not result.ok and result.reason == "card_identity_mismatch"
        children = assert_nested(timings(caplog), NAVIGATION[:-1])
        assert children[-1]["outcome"] == "rejected" and adb.typed == ["10001"]
        assert adb.taps == ["search", "search-focus", "result"]
    else:
        calls = []
        async def unavailable(*args, **kwargs):
            calls.append(1)
            raise RuntimeError("SYNTHETIC_NESTED_PRIVATE 10001")
        monkeypatch.setattr(ui, "_private_window", unavailable)
        with pytest.raises(RuntimeError, match="SYNTHETIC_NESTED_PRIVATE"):
            await ui.send(acct(), "10001", body)
        events = timings(caplog)
        children = assert_nested(events, ["preflight"])
        assert calls == [1] and children[-1]["status"] == "error"
        assert children[-1]["error_type"] == "RuntimeError"
        parent = next(row for row in events if row["stage"] == "qidian.open_chat" and row["phase"] == "end")
        assert parent["status"] == "error" and parent["error_type"] == "RuntimeError"
        assert not adb.typed
    assert "send" not in adb.taps
