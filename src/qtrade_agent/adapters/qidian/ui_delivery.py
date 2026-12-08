from __future__ import annotations
from typing import Optional, Callable
from ...bus import qidian_claim
from ...bus.native_guard import NativePermissionChanged, require_native_permission
from ...text import has_control_chars
from ...timing import timing_span
from ..base import Account
from .ui_controls import serial_of, SendOutcome
from .ui_profile import ProfileError, log, attr_normalize, search_key, Profile, Node
from .writers import WriterChanged, check_writer, drain
import asyncio
import re
from contextlib import nullcontext

class QidianDelivery:
    # ------------------------------------------------------------------ 发送(06 §2.9.5 / 02 §2.2.3)
    async def _send(self, acct: Account, native_id: str, text: str) -> SendOutcome:
        """搜索并打开目标会话（打开时核对一次身份）→ 输入 → 点发送 → **点完即返回**(确认走读库)。

        发送前不再进入资料卡。打开会话时已经核对过的窗口，点发送前只核对草稿仍在这个窗口里。
        """
        if has_control_chars(text):
            return SendOutcome(False, reason="text_has_control_chars")             # R6-48 的入口判据,UI 层再守一次
        if not text:
            return SendOutcome(False, reason="text_empty")
        try:
            p = self.profile_for(acct)
        except ProfileError as e:
            return SendOutcome(False, reason=f"profile_unavailable:{e}")
        try:
            with timing_span("qidian.prepare_ime", account_id=acct.id):
                ime_ready = await self.ensure_ime(acct, p)
            if not ime_ready:
                return SendOutcome(False, reason="adbkeyboard_not_default")            # 输入法没就位就不许打字
            strict = qidian_claim.current() is not None
            draft_ticket = None
            typed_directly = False
            if strict and not callable(self.private_commit) and not callable(getattr(self._adb, "shell_result", None)):
                return SendOutcome(False, reason="private_checked_submit_unavailable")
            expect = self._expected_title(acct, native_id)
            with timing_span("qidian.open_chat", account_id=acct.id):
                opened = await self._open_chat(acct, p, native_id, expect)
            if not opened.ok:
                return opened
            expect = opened.evidence.get("expect_title") or expect
            private = not native_id.startswith("g_")
            with timing_span("qidian.verify_before_input", account_id=acct.id):
                if opened.evidence.get("private_input_window"):
                    gate1 = opened
                elif private:
                    gate1 = await self._private_chat_action(acct, p, native_id, draft=None)
                else:
                    gate1 = await self._assert_session(acct, p, native_id, expect, where="before_input")
        except (NativePermissionChanged, WriterChanged):
            raise
        except RuntimeError as e:
            e.native_action_attempted = False
            raise
        if not gate1.ok:
            return gate1                                                           # 闸门1:不是目标会话,连字都不打
        with timing_span("qidian.input_text", account_id=acct.id):
            if not private and not await self._tap_anchor(acct, p, "chat_input"):
                return SendOutcome(False, reason="anchor_not_found:chat_input")
            if private:
                window = opened.evidence.get("private_input_window") or gate1.evidence["window"]
                if await self._private_window(acct, p, "private_chat") != window:
                    return SendOutcome(False, reason="private_chat_changed")
            if strict:
                nodes = await self._dump(acct, p)
                editor = self._private_node(nodes, p, "chat_input")
                if editor is None or not editor.has_text or editor.text != "":
                    return SendOutcome(False, reason="private_existing_or_unreadable_draft")
                require_native_permission()
            else:
                await self._clear_text(acct, p)
            if private and await self._private_window(acct, p, "private_chat") != window:
                return SendOutcome(False, reason="private_chat_changed")
            write = getattr(self.private_commit, "write_if_empty", None) if strict else None
            if callable(write):
                draft_ticket = await drain(write(acct, window=window, native_id=native_id, text=text,
                                                 trace_id=qidian_claim.current().trace_id))
                if not draft_ticket:
                    return SendOutcome(False, reason="private_conditional_draft_not_owned_check_draft")
            else:
                if strict:
                    check_writer()
                    require_native_permission()
                await self._input_text(acct, p, text)
                typed_directly = strict and private and not callable(self.private_commit)
        if p.verify_input and not private:
            with timing_span("qidian.verify_input", account_id=acct.id):
                back = await self._read_input(acct, p)
            # 控件树把换行留在 text 里。期望值换成空格后，回读也换一次再比；两边换完仍不同才拒发。
            if back is None or attr_normalize(back) != attr_normalize(text):
                trace = {"back_is_none": back is None, "expect_len": len(text),
                         "back_len": len(back) if back is not None else None}
                log.error(
                    "企点输入回读不符 account=%s native_id=%s back_is_none=%s expect_len=%s back_len=%s",
                    acct.id, native_id, trace["back_is_none"], trace["expect_len"], trace["back_len"],
                )
                return SendOutcome(False, reason="input_readback_mismatch", evidence={"trace": trace})
        with timing_span("qidian.verify_before_send", account_id=acct.id):
            if private:
                # 打开会话时已核对过身份。这里留在当前聊天窗口，回读草稿后点发送，不再进资料卡。
                # 点发送之后丢失回执是不确定的，只有点发送之前的明确拒绝才可以清草稿。
                try:
                    result = await self._private_chat_action(acct, p, native_id, draft=text,
                                                             reuse_window=window, prove_identity=False)
                except NativePermissionChanged:
                    if not strict:
                        raise
                    result = SendOutcome(False, reason="xunjia_native_permission_changed")
                if strict and not result.ok:
                    same_window = await self._private_window(acct, p, "private_chat") == window
                    clear = getattr(self.private_commit, "clear_if_owned", None)
                    cleaned = False
                    if same_window and draft_ticket and callable(clear):
                        check_writer()
                        cleaned = await drain(clear(acct, window=window, text=text, trace_id=qidian_claim.current().trace_id,
                                                    ticket=draft_ticket)) is True
                    elif same_window and typed_directly:
                        nodes = await self._dump(acct, p)
                        editor = self._private_node(nodes, p, "chat_input")
                        back = editor.text if editor is not None and editor.has_text else None
                        if back is not None and attr_normalize(back) == attr_normalize(text):
                            check_writer()
                            await self._clear_text(acct, p)
                            cleaned = True
                    if cleaned:
                        return result
                    return SendOutcome(False, reason=result.reason + ":check_draft", evidence=result.evidence)
                return SendOutcome(True, evidence={"native_id": native_id, "title": expect, **result.evidence}) if result.ok else result
            gate2 = await self._assert_session(acct, p, native_id, expect, where="before_send")
        if not gate2.ok:
            return gate2                                                           # 闸门2:打完字到点发送之间会话被切走
        with timing_span("qidian.tap_send", account_id=acct.id):
            tapped = await self._tap_anchor(acct, p, "chat_send")
        if not tapped:
            return SendOutcome(False, reason="anchor_not_found:chat_send")
        # 🔴 点完即返回并让出队列(R6-38):确认 = poll 的 ingest 合并,bus 在队列外等,这里**不** scrape。
        return SendOutcome(True, evidence={"native_id": native_id, "title": expect})

    def _expected_title(self, acct: Account, native_id: str) -> Optional[str]:
        """会话显示名(库里已知则用它做标题期望值);查不到回 ``None``,改由名片页现读。"""
        if self._store is None:
            return None
        try:
            rows = self._store.list_sessions(account_id=acct.id)
        except Exception as e:                                                     # store 不可用不该反噬发送前校验
            log.warning("查会话名失败(account=%s):%s", acct.id, e)
            return None
        want = f"{acct.id}:{native_id}"
        for r in rows:
            if r.get("native_id") == native_id or r.get("id") == want:
                name = r.get("name")
                return name if name and name not in (native_id, search_key(native_id)) else None
        return None

    async def _private_chat_action(self, acct: Account, p: Profile, native_id: str,
                                   *, draft: Optional[str], reuse_window: str = "",
                                   prove_identity: bool = True) -> SendOutcome:
        """Bind this action to the current chat's profile, then restore that exact chat window."""
        where = "before_input" if draft is None else "before_send"
        failed = SendOutcome(False, reason="private_identity_unverified", evidence={"where": where})
        if not re.fullmatch(r"[0-9]{5,20}", native_id):
            return failed
        chat = reuse_window or (await self._wait_private_window(acct, p, ("private_chat",)))[1]
        if not chat:
            return failed
        settings = ""
        card_kind, card = "", ""
        card_types = ("private_card", "private_web_card")

        async def snapshot(activity: str, window: str, ready: Callable[[list[Node]], bool],
                           attempts: int = 2) -> list[Node]:
            for attempt in range(attempts):
                nodes = await self._optional_nodes(acct, p)
                if await self._private_window(acct, p, activity) != window:
                    return []
                if ready(nodes):
                    return nodes
                if attempt + 1 < attempts:
                    await self._sleep(0.25)
            return []

        def is_chat(ns: list[Node]) -> bool:
            return (self._private_node(ns, p, "chat_input") is not None
                    and self._private_node(ns, p, "chat_message_list") is not None
                    and self._private_node(ns, p, "private_settings_button", button=True) is not None)

        async def restore(after_proof: bool) -> bool:
            kind, token = await self._private_focus(acct, p, ("private_chat", "private_settings", *card_types))
            if after_proof and (kind, token) != (card_kind, card):
                return False
            if card and (kind, token) == (card_kind, card):
                await self._shell(acct, "input keyevent 4")
                kind, token = await self._wait_private_window(acct, p, ("private_settings",))
            if settings and (kind, token) == ("private_settings", settings):
                await self._shell(acct, "input keyevent 4")
                kind, token = await self._wait_private_window(acct, p, ("private_chat",))
            return (kind, token) == ("private_chat", chat)

        async def read_peer() -> bool:
            nonlocal settings, card_kind, card
            _, settings = await self._wait_private_window(acct, p, ("private_settings",))
            if not settings:
                return False
            nodes = await snapshot("private_settings", settings,
                                   lambda ns: self._private_node(ns, p, "private_profile_button", button=True) is not None)
            profile_button = self._private_node(nodes, p, "private_profile_button", button=True)
            if profile_button is None:
                return False
            await self._tap(acct, *profile_button.center, p)
            # A native CQQ card may redirect to its enterprise WebView. An
            # incomplete tree can be retried, an actual different peer cannot.
            async with asyncio.timeout(p.timeout("private_profile_load_s", 7.0)):
                for attempt in range(20):
                    kind, token = await self._private_focus(acct, p, card_types)
                    if token:
                        if card and (kind, token) != (card_kind, card):
                            if card_kind != "private_card" or kind != "private_web_card":
                                return False
                        card_kind, card = kind, token
                        nodes = await self._optional_nodes(acct, p)
                        if await self._private_window(acct, p, kind) == token:
                            matched = self._private_card_matches(kind, nodes, p, native_id)
                            if matched is not None:
                                failed.evidence["wrong_number"] = not matched
                                return matched
                    if attempt < 19:
                        await self._sleep(0.2)
            return False

        if prove_identity:
            nodes = await snapshot("private_chat", chat, is_chat, attempts=1 if reuse_window else 2)
            button = self._private_node(nodes, p, "private_settings_button", button=True)
            if button is None:
                failed.evidence["returned"] = await self._private_window(acct, p, "private_chat") == chat
                return failed
            await self._tap(acct, *button.center, p)
            try:
                matched = await read_peer()
            except (ValueError, TimeoutError):
                matched = False
            returned = await restore(after_proof=matched)
            if not matched or not returned:
                failed.evidence["returned"] = returned
                return failed
        verify = timing_span("qidian.verify_input", account_id=acct.id) if draft is not None else nullcontext()
        with verify:
            nodes = await snapshot("private_chat", chat, is_chat)
            editor = self._private_node(nodes, p, "chat_input")
            if draft is not None:
                back = editor.text if editor and editor.has_text else None
                if back is None or attr_normalize(back) != attr_normalize(draft):
                    trace = {"back_is_none":back is None, "expect_len":len(draft),
                             "back_len":len(back) if back is not None else None}
                    return SendOutcome(False, reason="input_readback_mismatch", evidence={"where":where,"trace":trace})
        if editor is None:
            return failed
        if draft is None:
            await self._tap(acct, *editor.center, p)
        else:
            strict = qidian_claim.current()
            send = self._private_node(nodes, p, "chat_send", button=True)
            if send is None:
                return SendOutcome(False, reason="anchor_not_found:chat_send", evidence={"where": where})
            with timing_span("qidian.tap_send", account_id=acct.id):
                require_native_permission()
                check_writer()
                if strict is not None and callable(self.private_commit):
                    def authorize():
                        check_writer()
                        require_native_permission()
                        return True
                    authorize.trace_id = strict.trace_id
                    try:
                        receipt = await drain(self.private_commit(acct, window=chat, native_id=native_id, text=draft,
                                                                  send_xy=send.center, authorize=authorize))
                    except Exception as exc:
                        # Once handed to the native provider, no exception proves
                        # it did not submit, including a lost reply or changed writer.
                        raise RuntimeError("qidian_native_commit_outcome_unknown") from exc
                    if isinstance(receipt, dict) and receipt.get("committed") is False:
                        return SendOutcome(False, reason="atomic_commit_rejected")
                    if not isinstance(receipt, dict) or receipt.get("committed") is not True:
                        raise RuntimeError("qidian_native_commit_outcome_unknown")
                    return SendOutcome(True, evidence={"window":chat, "action_native_id":receipt.get("native_id"),
                                                       "action_occurred_at":receipt.get("occurred_at")})
                if not await self._tap_private_send(acct, chat, send):
                    return SendOutcome(False, reason="private_chat_changed", evidence={"where": where})
                return SendOutcome(True, evidence={"native_id": native_id, "window": chat,
                                                   "action_tapped_at": self._clock() / 1000})
        return SendOutcome(True, evidence={"native_id": native_id, "window": chat})
