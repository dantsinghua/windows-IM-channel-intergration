from __future__ import annotations
import asyncio
import re
from ..base import Account
from .ui_controls import SendOutcome
from .ui_profile import Profile, Node, find_node, search_key
from typing import Optional
from ...bus import qidian_claim
from ...timing import timing_span

class QidianSearch:
    async def _prepare_search_home(self, acct: Account, p: Profile) -> SendOutcome:
        """Leave a verified organization search before using the shared search id."""
        failed = SendOutcome(False, reason="search_context_unverified")
        focus = await self._foreground(acct)
        if focus[0] != p.package:
            return SendOutcome(False, reason="anchor_not_found:search_entry")

        def activity(key: str, current: tuple[str, str]) -> bool:
            pattern = p.activities.get(key)
            return bool(current[0] == p.package and pattern and re.search(pattern, current[1]))

        if not any(activity(key, focus) for key in ("organization", "organization_search")):
            return SendOutcome(True)

        def matches(nodes: list[Node], name: str) -> list[Node]:
            anchor = p.anchor(name)
            rid = anchor.get("id")
            if not rid:
                return []
            texts = anchor.get("text_any")
            if name in ("messages_tab", "messages_title") and (not isinstance(texts, (list, tuple)) or not texts):
                return []
            return [n for n in nodes if n.rid == rid and (not texts or n.text in texts)
                    and n.bounds[0] >= 0 and n.bounds[1] >= 0
                    and n.bounds[2] > n.bounds[0] and n.bounds[3] > n.bounds[1]]

        async def navigate(name: str, before: tuple[str, str]) -> bool:
            nodes = await self._dump(acct, p)
            if await self._foreground(acct) != before:
                return False
            choices = matches(nodes, name)
            if len(choices) != 1:
                return False
            if not await self._tap_anchor(acct, p, name, choices):
                return False
            await self._sleep(p.timeout("ui_settle_s", 0.5))
            return True

        try:
            async with asyncio.timeout(max(10.0, p.timeout("search_s", 10.0) * 2)):
                if activity("organization_search", focus):
                    if not await navigate("organization_search_cancel", focus):
                        return failed
                    focus = await self._foreground(acct)
                if not activity("organization", focus):
                    return failed
                if not await navigate("organization_back", focus):
                    return failed
                focus = await self._foreground(acct)
                if not activity("main", focus) or not await navigate("messages_tab", focus):
                    return failed
                focus = await self._foreground(acct)
                if not activity("main", focus):
                    return failed
                nodes = await self._dump(acct, p)
                if (await self._foreground(acct) != focus
                        or len(matches(nodes, "messages_title")) != 1
                        or len(matches(nodes, "main_marker")) != 1
                        or find_node(nodes, p.anchor("chat_input")) is not None):
                    return failed
                return SendOutcome(True, evidence={"normalized_search": True})
        except (ValueError, TimeoutError):
            return failed

    async def _open_contacts_search(self, acct: Account, p: Profile,
                                    before: tuple[str, str], nodes: list[Node]) -> bool:
        """The verified messages page has no search field in Qidian 6.9.7.

        Navigate via the uniquely identified contacts tab, then verify its title
        and search field. Never use a coordinate fallback or an unrelated tab.
        """
        def exact(nodes: list[Node], name: str) -> list[Node]:
            anchor = p.anchor(name)
            rid, texts = anchor.get("id"), anchor.get("text_any")
            if not rid or not isinstance(texts, (list, tuple)) or not texts:
                return []
            return [n for n in nodes if n.rid == rid and n.text in texts
                    and n.bounds[0] >= 0 and n.bounds[1] >= 0
                    and n.bounds[2] > n.bounds[0] and n.bounds[3] > n.bounds[1]]
        try:
            if before[0] != p.package or not re.search(p.activities["main"], before[1]):
                return False
            if not nodes:
                nodes = await self._dump(acct, p)
            tabs = exact(nodes, "contacts_tab")
            on_messages_home = (len(exact(nodes, "messages_title")) == 1
                                and find_node(nodes, p.anchor("main_marker")) is not None)
            on_tabbed_home = len(exact(nodes, "messages_tab")) == 1
            if (len(tabs) != 1 or not (on_messages_home or on_tabbed_home)
                    or find_node(nodes, p.anchor("chat_input")) is not None
                    or await self._foreground(acct) != before):
                return False
            await self._tap(acct, *tabs[0].center, p)
            budget = max(.1, p.timeout("search_s", 10.0))
            deadline = self._clock() + int(budget * 1000)
            async with asyncio.timeout(budget):
                while self._clock() < deadline:
                    focus = await self._foreground(acct)
                    if focus != before:
                        return False
                    nodes = await self._dump(acct, p)
                    if (len(exact(nodes, "contacts_title")) == 1
                            and find_node(nodes, p.anchor("chat_input")) is None
                            and await self._foreground(acct) == focus
                            and await self._tap_anchor(acct, p, "search_entry", nodes)):
                        return True
                    await self._sleep(max(.05, min(.2, p.timeout("poll_interval_s", 1.0))))
        except (ValueError, TimeoutError):
            return False
        return False

    async def _wait_search_entry(self, acct: Account, p: Profile) -> bool:
        """一次 BACK 后只等待新界面，不再导航；外应用、登录/验证页立即停止。"""
        budget = max(0.1, p.timeout("search_s", 10.0))
        deadline = self._clock() + int(budget * 1000)

        def allowed(fg: tuple[str, str]) -> bool:
            return fg[0] == p.package and any(
                re.search(p.activities.get(key, r"(?!)"), fg[1])
                for key in ("main", "chat", "search"))

        try:
            async with asyncio.timeout(budget):
                while True:
                    before = await self._foreground(acct)
                    if not allowed(before):
                        return False
                    nodes = await self._optional_nodes(acct, p)
                    after = await self._foreground(acct)
                    if not allowed(after):
                        return False
                    blob = "\n".join(n.text + "\u0000" + n.desc for n in nodes)
                    if (any(find_node(nodes, p.anchor(key)) is not None for key in (
                            "agree_button", "login_account", "login_password", "relogin_button"))
                            or any(word in blob for words in p.markers.values() for word in words)):
                        return False
                    if before == after and (await self._tap_anchor(acct, p, "search_entry", nodes)
                                            or await self._open_contacts_search(acct, p, before, nodes)):
                        return True
                    remaining = (deadline - self._clock()) / 1000
                    if remaining <= 0:
                        return False
                    await self._sleep(min(max(0.05, p.timeout("poll_interval_s", 1.0)), remaining))
        except TimeoutError:
            return False

    async def _open_chat(self, acct: Account, p: Profile, native_id: str, expect: Optional[str]) -> SendOutcome:
        """私聊只有通过当前资料号校验才可复用。搜索可直接进入聊天页或先打开名片。"""
        private = not native_id.startswith("g_")
        with timing_span("qidian.open_chat.preflight", account_id=acct.id) as timing:
            if private:
                if not re.fullmatch(r"[0-9]{5,20}", native_id):
                    return SendOutcome(False, reason="invalid_private_id")
                current = await self._private_window(acct, p, "private_chat")
                if current:
                    gate = await self._private_chat_action(acct, p, native_id, draft=None, reuse_window=current)
                    if gate.ok:
                        timing["outcome"] = "matched"
                        return SendOutcome(True, evidence={"expect_title": expect, "reused": True,
                                                           "private_input_window": current})
                    if not gate.evidence.get("returned"):
                        return gate
            matched = not private and (await self._assert_session(acct, p, native_id, expect, where="preflight")).ok
            timing["outcome"] = "matched" if matched else "navigate"
        if matched:
            return SendOutcome(True, evidence={"expect_title": expect, "reused": True})
        with timing_span("qidian.open_chat.launch", account_id=acct.id):
            await self._launch(acct, p)                                            # 回主界面(比连点 BACK 确定)
        with timing_span("qidian.open_chat.prepare_home", account_id=acct.id):
            prepared = await self._prepare_search_home(acct, p)
        if not prepared.ok:
            return prepared
        with timing_span("qidian.open_chat.search_entry", account_id=acct.id):
            before = await self._foreground(acct)
            nodes = await self._optional_nodes(acct, p)
            if before != await self._foreground(acct):
                return SendOutcome(False, reason="search_context_unverified")
            if (not await self._tap_anchor(acct, p, "search_entry", nodes)
                    and not await self._open_contacts_search(acct, p, before, nodes)):
                pkg, activity = await self._foreground(acct)
                current_nodes = await self._optional_nodes(acct, p)
                if (pkg != p.package or not re.search(p.activities["chat"], activity)
                        or find_node(current_nodes, p.anchor("chat_input")) is None
                        or await self._foreground(acct) != (pkg, activity)):
                    return SendOutcome(False, reason="anchor_not_found:search_entry")
                # Prefer the verified chat toolbar: a hardware BACK may only hide
                # the IME and leave this same chat open. Never use fixed coordinates.
                if not await self._tap_anchor(acct, p, "chat_back", current_nodes):
                    await self._shell(acct, "input keyevent 4")
                await self._sleep(p.timeout("ui_settle_s", 0.5))
                if not await self._wait_search_entry(acct, p):
                    return SendOutcome(False, reason="anchor_not_found:search_entry")
            if prepared.evidence.get("normalized_search"):
                package, activity = await self._foreground(acct)
                if package != p.package or not re.search(p.activities["search"], activity):
                    return SendOutcome(False, reason="search_context_unverified")
            if private:
                _, window = await self._wait_private_window(acct, p, ("private_search",))
                if not window:
                    return SendOutcome(False, reason="search_context_unverified")
                nodes = await self._optional_nodes(acct, p)
                editor = self._private_node(nodes, p, "private_search_input")
                if (editor is None or editor.cls != "android.widget.EditText"
                        or await self._private_window(acct, p, "private_search") != window):
                    return SendOutcome(False, reason="search_context_unverified")
                await self._tap(acct, *editor.center, p)
                if await self._private_window(acct, p, "private_search") != window:
                    return SendOutcome(False, reason="search_context_unverified")
        with timing_span("qidian.open_chat.search_clear", account_id=acct.id):
            await self._clear_text(acct, p)
        with timing_span("qidian.open_chat.search_input", account_id=acct.id):
            await self._input_text(acct, p, search_key(native_id))
        if private and qidian_claim.current() is not None:
            return await self._open_private_result(acct, p, native_id, window, expect)
        with timing_span("qidian.open_chat.search_results", account_id=acct.id):
            search_budget = max(0.1, p.timeout("search_s", 10.0))
            search_deadline = self._clock() + int(search_budget * 1000)
            result_title = None
            try:
                async with asyncio.timeout(search_budget):
                    while True:
                        search_nodes = await self._optional_nodes(acct, p)
                        result = find_node(search_nodes, p.anchor("search_result_first"))
                        if result is not None:
                            x1, y1, x2, y2 = result.bounds
                            inside = [n for n in search_nodes if x1 <= n.bounds[0] <= n.bounds[2] <= x2
                                      and y1 <= n.bounds[1] <= n.bounds[3] <= y2]
                            label = find_node(inside, p.anchor("chat_title"))
                            result_title = (label.text if label else result.text) or None
                        if await self._tap_anchor(acct, p, "search_result_first", search_nodes):
                            break
                        remaining = (search_deadline - self._clock()) / 1000
                        if remaining <= 0:
                            return SendOutcome(False, reason="anchor_not_found:search_result_first")
                        await self._sleep(min(max(0.05, p.timeout("poll_interval_s", 1.0)), remaining))
            except TimeoutError:
                return SendOutcome(False, reason="anchor_not_found:search_result_first")
        with timing_span("qidian.open_chat.card_identity", account_id=acct.id) as timing:
            if private:
                landing, window = await self._wait_private_window(
                    acct, p, ("private_chat", "private_card", "private_web_card"))
                if landing == "private_chat":
                    timing["outcome"] = "direct_chat"
                    return SendOutcome(True, evidence={"expect_title": result_title or expect})
                if not landing:
                    return SendOutcome(False, reason="unverified_search_destination")
            try:
                nodes = await self._dump(acct, p)
            except ValueError as e:
                return SendOutcome(False, reason=f"card_tree_unavailable:{e}")
            key = search_key(native_id)
            if private:
                matched = (await self._private_window(acct, p, landing) == window
                           and self._private_card_matches(landing, nodes, p, native_id) is True)
            else:
                ident = find_node(nodes, p.anchor("card_identity"))
                identity_text = (ident.text + "\u0000" + ident.desc if ident is not None
                                 else "\n".join(n.text + "\u0000" + n.desc for n in nodes))
                matched = bool(re.search(r"(?<!\d)" + re.escape(key) + r"(?!\d)", identity_text))
            if not matched:
                timing["outcome"] = "rejected"
                return SendOutcome(False, reason="card_identity_mismatch", evidence={"want": key})
            timing["outcome"] = "verified"
            title = result_title or expect or (find_node(nodes, p.anchor("chat_title")).text if find_node(nodes, p.anchor("chat_title")) else None)
        with timing_span("qidian.open_chat.enter_chat", account_id=acct.id):
            if not await self._tap_anchor(acct, p, "card_send_msg", nodes):
                return SendOutcome(False, reason="anchor_not_found:card_send_msg")
        return SendOutcome(True, evidence={"expect_title": title})
