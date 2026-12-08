from __future__ import annotations
import asyncio
import re
from typing import Optional
from .ui_controls import SendOutcome, _FOCUS_RE, serial_of
from .ui_profile import Profile, Node, search_key, find_node
import shlex
from ...bus import qidian_claim
from ...bus.native_guard import require_native_permission
from ..base import Account
from .writers import check_writer, drain

class QidianPrivateChat:
    async def _open_private_result(self, acct, p, native_id, search_window, expect):
        tried = set()
        anchor = p.anchor("search_result_first")
        try:
            async with asyncio.timeout(p.timeout("search_s", 10) + 3*p.timeout("private_profile_load_s", 14)):
                for _ in range(3):
                    pick = None
                    for _ in range(24):
                        nodes = await self._dump(acct, p)
                        if await self._private_window(acct, p, "private_search") != search_window:
                            return SendOutcome(False, reason="search_context_unverified")
                        editor = self._private_node(nodes, p, "private_search_input")
                        if tried and (editor is None or editor.text != search_key(native_id)):
                            return SendOutcome(False, reason="search_query_changed")
                        occurrences = {}
                        for candidate in nodes:
                            if candidate.rid != anchor.get("id") or candidate.package != p.package:
                                continue
                            x1, y1, x2, y2 = candidate.bounds
                            if x2 <= x1 or y2 <= y1:
                                continue
                            labels = tuple((n.rid,n.text,n.desc) for n in nodes
                                if x1 <= n.bounds[0] < n.bounds[2] <= x2 and y1 <= n.bounds[1] < n.bounds[3] <= y2)
                            index = occurrences.get(labels, 0)
                            occurrences[labels] = index+1
                            identity = (labels, index)
                            if identity not in tried:
                                pick = (candidate, identity)
                                break
                        if pick:
                            break
                        await self._sleep(0.2)
                    if not pick:
                        return SendOutcome(False, reason="anchor_not_found:search_result_first")
                    await self._tap(acct, *pick[0].center, p)
                    tried.add(pick[1])
                    kind, token = await self._wait_private_window(acct, p, ("private_chat","private_card","private_web_card"))
                    if not token:
                        return SendOutcome(False, reason="unverified_search_destination")
                    if kind == "private_chat":
                        gate = await self._private_chat_action(acct, p, native_id, draft=None, reuse_window=token)
                        if gate.ok:
                            return SendOutcome(True, evidence={"expect_title": expect,"private_input_window": token})
                        if not gate.evidence.get("wrong_number") or not gate.evidence.get("returned"):
                            return gate
                    else:
                        async with asyncio.timeout(p.timeout("private_profile_load_s", 14)):
                            for _ in range(40):
                                nodes = await self._dump(acct, p)
                                if await self._private_window(acct, p, kind) != token:
                                    return SendOutcome(False, reason="card_window_changed")
                                matched = self._private_card_matches(kind, nodes, p, native_id)
                                if matched is False:
                                    break
                                if matched and await self._tap_anchor(acct, p, "card_send_msg", nodes):
                                    _, chat_token = await self._wait_private_window(acct, p, ("private_chat",))
                                    if not chat_token:
                                        return SendOutcome(False, reason="unverified_search_destination")
                                    gate = await self._private_chat_action(
                                        acct, p, native_id, draft=None, reuse_window=chat_token, prove_identity=False
                                    )
                                    if not gate.ok:
                                        return gate
                                    return SendOutcome(True, evidence={"expect_title": expect, "private_input_window": chat_token})
                                await self._sleep(0.2)
                            else:
                                return SendOutcome(False, reason="card_identity_unverified")
                    if await self._private_window(acct, p, kind) != token:
                        return SendOutcome(False, reason="private_window_changed")
                    await self._shell(acct, "input keyevent 4")
                    if (await self._wait_private_window(acct, p, ("private_search",)))[1] != search_window:
                        return SendOutcome(False, reason="search_context_unverified")
        except (ValueError, TimeoutError):
            return SendOutcome(False, reason="private_search_unverified")
        return SendOutcome(False, reason="card_identity_mismatch")

    def _private_web_card_matches(self, nodes: list[Node], p: Profile, native_id: str) -> Optional[bool]:
        """Read the account label beside the profile photo, inside the verified native WebView."""
        frame = self._private_node(nodes, p, "private_web_frame")
        origin = self._private_node(nodes, p, "private_web_origin")
        if frame is None or origin is None or origin.text not in p.anchor("private_web_origin").get("text_any", ()):
            return None
        indexed = {n.order: n for n in nodes}
        children: dict[int, list[Node]] = {}
        for node in nodes:
            if node.parent is not None:
                children.setdefault(node.parent, []).append(node)

        def native_parent(node: Node, rid: str) -> Optional[Node]:
            parent = indexed.get(node.parent)
            return parent if (parent and parent.package == p.package and parent.rid == f"{p.package}:id/{rid}") else None

        # The origin label is native browser chrome, beside the WebView wrapper.
        wrapper = native_parent(frame, "webview_wrapper")
        tips = native_parent(origin, "browser_tips")
        viewport = native_parent(wrapper, "fullscreen_webview_content") if wrapper else None
        if (frame.package != p.package or frame.cls != "android.widget.FrameLayout"
                or origin.package != p.package or origin.cls != "android.widget.TextView"
                or tips is None or viewport is None or tips.parent != viewport.order):
            return None

        view = "android.view.View"
        web = "android.webkit.WebView"
        label = "android.widget.TextView"

        def types(items: list[Node], *expected: str) -> bool:
            return tuple(n.cls for n in items) == expected and all(n.package == p.package for n in items)

        # Follow only the document root and its first (header) section. Later
        # sections contain customizable contact information, including numbers.
        section = frame
        for cls in (web, web, view, view, view):
            items = children.get(section.order, [])
            if not types(items, cls):
                return None
            section = items[0]
        body_and_footer = children.get(section.order, [])
        if not types(body_and_footer, view, view):
            return None
        sections = children.get(body_and_footer[0].order, [])
        if not sections or not types(sections[:1], view):
            return None
        header = children.get(sections[0].order, [])
        if not types(header, view, view) or not types(children.get(header[0].order, []), "android.widget.Image"):
            return None
        fields = children.get(header[1].order, [])
        if not types(fields, label, label, view) or not types(children.get(fields[2].order, []), "android.widget.ListView"):
            return None
        name, account, _ = fields
        if (not name.text or account.clickable or account.bounds[0] < 0 or account.bounds[1] < 0
                or account.bounds[2] <= account.bounds[0] or account.bounds[3] <= account.bounds[1]):
            return None
        number = re.fullmatch(r"企点号：([0-9]{5,20})", account.text)
        return number[1] == native_id if number else None

    def _private_card_matches(self, activity: str, nodes: list[Node], p: Profile, native_id: str) -> Optional[bool]:
        if activity == "private_web_card":
            return self._private_web_card_matches(nodes, p, native_id)
        if activity != "private_card":
            return None
        uin = self._private_node(nodes, p, "private_card_uin")
        number = re.fullmatch(r"QQ ([0-9]{5,20})", uin.text) if uin else None
        return number[1] == native_id if number else None

    async def _private_focus(self, acct: Account, p: Profile, activities: tuple[str, ...]) -> tuple[str, str]:
        """Identify the current native activity and its WindowState instance."""
        lines = [line.strip() for line in (await self._shell(acct, "dumpsys window")).splitlines()
                 if line.lstrip().startswith("mCurrentFocus=")]
        matches = list(_FOCUS_RE.finditer(lines[0])) if len(lines) == 1 else []
        if len(matches) != 1:
            return "", ""
        match = matches[0]
        token = match[0].split("{", 1)[1].split()[0]
        if (match[1] == p.package and re.fullmatch(r"[0-9a-fA-F]+", token)
                and lines[0][match.end():] == "}"):
            for activity in activities:
                if re.fullmatch(p.activities.get(activity, "(?!)"), match[2]):
                    return activity, lines[0].removeprefix("mCurrentFocus=")
        return "", ""

    async def _private_window(self, acct: Account, p: Profile, activity: str) -> str:
        return (await self._private_focus(acct, p, (activity,)))[1]

    async def _wait_private_window(self, acct: Account, p: Profile, activities: tuple[str, ...]) -> tuple[str, str]:
        try:
            async with asyncio.timeout(p.timeout("private_profile_load_s", 14)):
                for _ in range(70 if qidian_claim.current() is not None else 8):
                    activity, token = await self._private_focus(acct, p, activities)
                    if activity:
                        return activity, token
                    await self._sleep(0.2)
        except TimeoutError:
            pass
        return "", ""

    @staticmethod
    def _private_node(nodes: list[Node], p: Profile, name: str, *, button: bool = False) -> Optional[Node]:
        """Private navigation needs one visible resource ID. Never fall back to text or coordinates."""
        anchor = p.nodes.get(name, {})
        ids = {anchor.get("id"), *anchor.get("id_any", ())}
        candidates = [n for n in nodes if n.rid and n.rid in ids]
        if len(candidates) != 1:
            return None
        node = candidates[0]
        left, top, right, bottom = node.bounds
        if left < 0 or top < 0 or left >= right or top >= bottom or (button and not node.clickable):
            return None
        if anchor.get("desc_any") and not any(label in node.desc for label in anchor["desc_any"]):
            return None
        return node

    async def _tap_private_send(self, acct: Account, window: str, send: Node) -> bool:
        """Check the proven window again on the device immediately before injecting the tap."""
        x, y = send.center
        check_and_tap = (
            "qtrade_focus=$(dumpsys window | sed -n 's/^[[:space:]]*mCurrentFocus=//p'); "
            f'if [ "$qtrade_focus" != {shlex.quote(window)} ]; then '
            "echo QTRADE_FOCUS_CHANGED; exit 42; fi; "
            f"input tap {x} {y} && echo QTRADE_TAP_OK"
        )

        async def submit():
            # drain may schedule this write after another task has revoked it.
            check_writer()
            require_native_permission()
            return await self._adb.shell_result(serial_of(acct.id), "timeout 2 sh -c " + shlex.quote(check_and_tap),
                                                timeout_s=3)

        result = await drain(submit())
        if result.returncode == 42 and result.output.strip() == "QTRADE_FOCUS_CHANGED":
            return False
        if result.returncode == 0 and result.output.strip() == "QTRADE_TAP_OK":
            return True
        # The device could already have injected a tap when its reply was lost.
        raise RuntimeError("qidian_native_tap_outcome_unknown")

    async def _assert_session(self, acct: Account, p: Profile, native_id: str, expect: Optional[str], *,
                              where: str) -> SendOutcome:
        """🔴 发送前会话强校验(00 §11.3 [GATE]):前台必须是聊天页 **且** 标题/会话标识 == 目标。

        标题拿不到(企点聊天页常驻动画会把 ``uiautomator dump`` 卡住,参考实现记过这个坑)**就是校验不过** ——
        宁可不发,绝不发错。``dumpsys activity top`` 作为第二来源,由 profile 的 ``title_sources`` 开关。
        """
        pkg, act = await self._foreground(acct)
        if pkg != p.package or not re.search(p.activities["chat"], act):
            return SendOutcome(False, reason="not_in_chat_activity", evidence={"where": where, "fg": f"{pkg}/{act}"})
        want = {search_key(native_id), native_id} | ({expect} if expect else set())
        seen: list[str] = []
        if "uiautomator" in p.title_sources:
            nodes = await self._optional_nodes(acct, p)
            t = find_node(nodes, p.anchor("chat_title"))
            if t is not None:
                seen.append(t.text)
        if not any(s and s in want for s in seen) and "dumpsys_top" in p.title_sources:
            seen += await self._top_texts(acct)
        if any(s and s in want for s in seen):
            return SendOutcome(True, evidence={"where": where})
        return SendOutcome(False, reason="session_mismatch" if seen else "title_unavailable",
                           evidence={"where": where, "want": sorted(x for x in want if x), "seen": seen[:8]})
