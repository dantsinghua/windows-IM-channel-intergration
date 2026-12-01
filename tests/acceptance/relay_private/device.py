"""An Android UI at the shell boundary. No subprocess or socket is opened."""
import asyncio
import base64
from types import SimpleNamespace
from uuid import uuid4
from xml.etree import ElementTree as ET

from qtrade_agent.adapters.qidian.adapter import QidianAdapter
from qtrade_agent.adapters.qidian.ui import QidianUi
from qtrade_agent.models import Message, Session

from .lab import BODY, OTHER, PEER, SLOT, UID


class WritingCommit:
    def __init__(self, device):
        self.device = device

    async def __call__(self, acct, **request):
        return await self.device.commit(acct, **request)

    async def write_if_empty(self, acct, *, window, native_id, text, trace_id):
        device = self.device
        if (acct.id != SLOT or device.page != "chat" or device.window != window or device.peer != native_id
                or not device.readable or device.editor or not trace_id):
            return None
        device.editor = text
        ticket = uuid4().hex
        device.tickets[ticket] = (window, text, trace_id, device.edit_version)
        device.edit_log.append(("write", text))
        if device.after_write:
            device.after_write()
        return ticket


class OwnedCommit(WritingCommit):
    async def clear_if_owned(self, acct, *, window, text, trace_id, ticket=None):
        device = self.device
        device.clear_calls.append(trace_id)
        if (acct.id != SLOT or device.window != window or device.page != "chat"
                or device.editor != text or device.taps
                or device.tickets.get(ticket) != (window, text, trace_id, device.edit_version)):
            return False
        del device.tickets[ticket]
        device.edit_log.append(("owned-clear", device.editor))
        device.editor = ""
        return True


class Device:
    pkg = "com.tencent.qidian"
    ime = "com.android.adbkeyboard/.AdbIME"
    activities = {
        "home": "com.tencent.mobileqq.activity.SplashActivity",
        "search": "com.tencent.mobileqq.search.activity.GroupSearchActivity",
        "card": "com.tencent.qidian.card.QdCqqStandardCardActivity",
        "settings": "com.tencent.mobileqq.activity.ChatSettingActivity",
        "chat": "com.tencent.mobileqq.activity.ChatActivity",
    }

    def __init__(self, lab):
        self.lab = lab
        self.page = "chat"
        self.peer = PEER
        self.choices = [OTHER, PEER]
        self.edit_version = 0
        self.editor = ""
        self.query = ""
        self.readable = self.ime_ok = True
        self.card_origin = None
        self.card_samples = self.card_delay = 0
        self.proofs = []
        self.taps = []
        self.edit_log = []
        self.tickets = {}
        self.clear_calls = []
        self.reorder = False
        self.readback = True
        self.reply = True
        self.lost_reply_residual = ""
        self.emit_id = True
        self.after_write = None
        self.wait_commit = None
        self.entered_commit = asyncio.Event()
        self.native_id = "qd:880000501"
        self.native_seconds = int(lab.clock())

    @property
    def editor(self):
        return self._editor

    @editor.setter
    def editor(self, value):
        self._editor = value
        self.edit_version += 1

    @property
    def window(self):
        token = {"home": "a0", "search": "a1", "chat": "b1", "settings": "c1", "card": "d1"}[self.page]
        return f"Window{{{token} u0 {self.pkg}/{self.activities[self.page]}}}"

    def dump(self):
        root = ET.Element("hierarchy")

        def node(index, rid, *, text="", desc="", editable=False, clickable=True):
            ET.SubElement(root, "node", {"resource-id": self.pkg + ":id/" + rid,
                "text": text, "content-desc": desc, "package": self.pkg, "bounds": f"[0,{20*index}][20,{20*index+20}]",
                "class": "android.widget.EditText" if editable else "android.widget.TextView",
                "clickable": str(clickable).lower()})

        if self.page == "chat":
            if self.readable:
                node(1, "input", text=self.editor, editable=True)
            node(2, "listView1")
            node(3, "ivTitleBtnRightImage", desc="聊天设置")
            if self.editor:
                node(4, "fun_btn", text="发送")
        elif self.page == "settings":
            node(5, "friendInfoCard")
        elif self.page == "card":
            self.card_samples += 1
            if self.card_samples > self.card_delay:
                node(6, "cqq_qq_num", text="QQ " + self.peer)
            node(7, "action_send", text="发消息")
        elif self.page == "home":
            node(0, "et_search_keyword", desc="搜索")
            node(11, "recent_chat_list")
        elif self.page == "search":
            node(0, "et_search_keyword", editable=True, text=self.query)
            if self.query:
                for i, peer in enumerate(self.choices):
                    node(8+i, "item1", text="候选 " + peer)
        return ET.tostring(root, encoding="unicode")

    async def sleep(self, seconds):
        await asyncio.sleep(0)

    async def shell(self, serial, cmd):
        if cmd == "dumpsys window":
            return "mCurrentFocus=" + self.window
        if "uiautomator dump" in cmd:
            return self.dump()
        if cmd == "ime list -s":
            return self.ime
        if cmd.startswith("ime set"):
            return ""
        if cmd == "settings get secure default_input_method":
            return self.ime if self.ime_ok else "foreign.ime"
        if cmd.startswith("am start -n"):
            self.page = "home"
        elif cmd.startswith("input tap "):
            index = (int(cmd.split()[-1])-10)//20
            previous = self.page
            if previous == "home" and index == 0:
                self.page = "search"
            elif previous == "search" and index >= 8:
                self.peer = self.choices[index-8]
                self.page, self.card_origin, self.card_samples = "card", "search", 0
            elif previous == "chat" and index == 3:
                self.page = "settings"
            elif previous == "settings" and index == 5:
                self.page, self.card_origin, self.card_samples = "card", "settings", 0
                self.proofs.append(self.peer)
            elif previous == "card" and index == 7:
                self.page = "chat"
        elif cmd == "input keyevent 4":
            if self.page == "card":
                self.page = self.card_origin
                if self.page == "search" and self.reorder:
                    self.choices = list(reversed(self.choices))
            elif self.page == "settings":
                self.page = "chat"
            elif self.page == "chat":
                self.page = "search"
        elif "ADB_CLEAR_TEXT" in cmd:
            if self.page == "chat":
                self.edit_log.append(("clear", self.editor))
                self.editor = ""
            elif self.page == "search":
                self.query = ""
        elif "ADB_INPUT_B64" in cmd:
            text = base64.b64decode(cmd.split()[-1]).decode()
            if self.page == "search":
                self.query += text
            elif self.page == "chat":
                self.editor += text
                self.edit_log.append(("write", text))
                if self.after_write:
                    self.after_write()
        else:
            raise AssertionError(f"undefined synthetic device operation: {cmd[:32]}")
        return ""

    async def shell_result(self, serial, cmd, *, timeout_s):
        assert "QTRADE_TAP_OK" in cmd
        self.taps.append((self.peer, self.editor))
        self.editor = ""
        return SimpleNamespace(returncode=0, output="QTRADE_TAP_OK")

    async def commit(self, acct, *, window, native_id, text, send_xy, authorize):
        self.entered_commit.set()
        if self.wait_commit:
            await self.wait_commit.wait()
        if (not authorize() or self.page != "chat" or self.window != window or self.peer != native_id
                or self.editor != text):
            return {"committed": False, "reason": "synthetic-comparison-failed"}
        self.taps.append((self.peer, self.editor))
        self.native_seconds = int(self.lab.clock())
        self.editor = ""
        if not self.reply:
            self.editor = self.lost_reply_residual
            raise OSError("synthetic native acknowledgement lost")
        if self.readback:
            self.native_row()
        if not self.emit_id:
            return {"committed": True}
        return {"committed": True, "native_id": self.native_id, "occurred_at": self.native_seconds}

    def native_row(self, *, peer=PEER, ext=None, seconds=None, text=BODY):
        return self.lab.store.ingest(Message(SLOT, "qidian", Session(SLOT, peer, "private"),
            "out", "text", text, int((self.native_seconds if seconds is None else seconds)*1000), "qidian_db",
            ext_msg_id=ext or self.native_id, sender_id=UID, self=True))

    def connect(self, *, capable=True, can_clear=True, can_write_ticket=True):
        commit = OwnedCommit(self) if can_clear else WritingCommit(self)
        if not can_write_ticket:
            # Existing device with a compare/commit capability and a clear
            # endpoint, without an atomic draft writer or ticket issuer.
            class LegacyCommit:
                __call__ = self.commit
                clear_if_owned = commit.clear_if_owned
            commit = LegacyCommit()
        ui = QidianUi(adb=self, clock=self.lab.clock.millis, sleep=self.sleep,
                      **({"private_commit": commit} if capable else {}))
        poller = SimpleNamespace(cfg=self.lab.config, clock=self.lab.clock.millis,
                                 poll_maindb=lambda *_: None)
        adapter = QidianAdapter(poller, sender=ui.send, store=self.lab.store)
        self.lab.bus.adapters["qidian"] = adapter
        return ui

    async def send(self, cmd):
        return await asyncio.to_thread(self.lab.ledger.execute, cmd, self.lab.port.native_send)
