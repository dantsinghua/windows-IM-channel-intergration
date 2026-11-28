"""企点 UI 执行层(登录 05 §2.1.1 ⑥~⑪ / 发送 06 §2.9.5 + 02 §2.2.3 qidian 行)。

`QidianAdapter` 的 `sender` 与 `AccountService` 的 `login_fn` 在本模块落地。**全部动作经注入的
``AdbBackend`` 执行**(不直接起 subprocess、不碰 docker),开发容器里注 ``runtime.FakeAdb``。

🔴 三条不可让步的口径:
1. **发送前对象校验**(00 §11.3 [GATE] / 02 §2.2.3 「发后对象校验」的前半):进了聊天页还要核对
   「这确实是目标会话」才允许打字与点发送 —— 参考实现 ``echo_loop_maindb.py::send()`` 只验「前台是企点」
   就点固定坐标,那是**会发错会话**的写法,本模块不照抄。校验不过 ⇒ 不发、回失败原因。
2. **点完即返回**(R6-38):点了发送键就返回并让出账号串行队列,**不在这里等读回** ——
   确认是 ``poll`` 的 ingest 合并,由 ``bus`` 在队列外等。
3. **不盲点**:坐标一律由控件树(``uiautomator dump`` 的 ``bounds``)算出;控件找不到就失败,
   **不退回魔法坐标**(profile 可显式开 ``coord_fallback.enabled``,缺省关,见 ``profiles/default.yaml``)。

定位表按 APK 版本成 profile(02 §2.2.3 G-15/P-36):``profiles/<apk_version>.yaml`` + ``default.yaml``,
选择 = 精确命中 → 同主次版本里最高的低版本(``QIDIAN_PROFILE_FALLBACK`` info)→ ``default.yaml``
(账号应置 ``degraded(UI_UNEXPECTED)``)。坏文件**拒绝加载但不拒绝启动**。
"""
from __future__ import annotations
import asyncio
import base64
import logging
import re
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from ...bus.native_guard import NativePermissionChanged, require_native_permission
from ...bus import qidian_claim
from ...text import has_control_chars
from ...timing import timing_span
from ...workflow.yaml_min import YamlError, safe_load
import shlex
import time
import xml.etree.ElementTree as ET
from typing import Any, Awaitable, Callable, Optional
from ...alerts import QIDIAN_PROFILE_FALLBACK
from ..base import Account
from .ui_search import QidianSearch
from .ui_controls import (
    ADB_PORT_BASE, QidianControls, UI_DUMP_CMD, UI_DUMP_PATH, _FOCUS_RE, _TOP_TEXT_RE, serial_of, LoginOutcome,
    SendOutcome, _postlogin_activity_visible,)
from .ui_delivery import QidianDelivery
from .ui_private import QidianPrivateChat
from .ui_profile import (
    Profile, ProfileError, _REQUIRED_NODES, _SEQ_RE, load_profiles, log, parse_profile, pick_profile,
    profiles_root, version_tuple, Node, _BOUNDS_RE, attr_normalize, find_node, parse_ui_xml, search_key,)
from .writers import DeviceWriters, WriterChanged, check_writer, drain

class QidianUi(QidianControls, QidianSearch, QidianPrivateChat, QidianDelivery):
    """企点控件层。构造只建对象,**不连任何设备**;每个方法自己带超时与可观察的失败原因。"""

    def __init__(self, *, adb, profiles: Optional[dict[str, Profile]] = None, profile_dir: Any = None,
                 store=None, alerts=None, clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 sleep: Optional[Callable[[float], Awaitable[None]]] = None,
                 on_default_profile: Optional[Callable[[str, Optional[str]], None]] = None, private_commit=None):
        self._adb = adb
        self.private_commit = private_commit or getattr(adb, "commit_private_draft", None)
        self.writers = DeviceWriters()
        self.profiles = profiles if profiles is not None else load_profiles(profile_dir)
        self._store = store
        self._alerts = alerts
        self._clock = clock
        self._sleep = sleep or asyncio.sleep
        #: 落到 ``default.yaml`` 时通知装配方(02 §2.2.3 要求账号 ``degraded(UI_UNEXPECTED)``;
        #: 状态迁移是 ``AccountService.transition`` 的职责,本层只报事实、不自己迁移)。
        self._on_default_profile = on_default_profile
        self._prepared_login: dict[str, bool] = {}

    # ------------------------------------------------------------------ profile
    def profile_for(self, acct: Account) -> Profile:
        p, how = pick_profile(self.profiles, acct.app_version)
        if p is None:
            raise ProfileError("没有任何可用的企点 profile(含 default.yaml)")
        if how == "fallback" and self._alerts is not None:
            # 码已登记(02 §3.7 = info,见 alerts.REGISTERED);severity 仍显式传同值 —— 既有开发者测试
            # 断言的是「本调用给出 info」这件事,行为等价,不动它的断言
            self._alerts.firing(QIDIAN_PROFILE_FALLBACK, subject=f"account:{acct.id}", severity="info", account_id=acct.id,
                                evidence={"app_version": acct.app_version, "profile": p.version})
        elif how == "default" and acct.app_version:
            # 02 §2.2.3:落到 default 时账号应 degraded(UI_UNEXPECTED)。状态迁移归 accounts —— 本层只报事实。
            log.warning("企点 profile 落到 default(account=%s app_version=%s):定位表未必匹配,账号应置 degraded(UI_UNEXPECTED)",
                        acct.id, acct.app_version)
            if self._on_default_profile is not None:
                try:
                    self._on_default_profile(acct.id, acct.app_version)
                except Exception:                        # 通知失败不许影响登录/发送本身
                    log.exception("profile 落 default 的降级通知失败(account=%s)", acct.id)
        return p

    async def login(self, acct: Account, login_account: Optional[str], secret: Optional[str]) -> LoginOutcome:
        """⑥ 设 IME → ⑦ 首拉起 + 同意协议 → ⑧ force-stop + 再拉起 → ⑩ 填账密点登录 → ⑪ 轮询判定。

        免登命中(⑬ 登录态从 /data 卷恢复)⇒ 跳过 ⑩ 直接判定。被踢后画面停在「重新登录」⇒ 先点它再填。
        需要短信/滑块/设备确认 ⇒ 回对应 ``WAIT_*`` **交人处理,不硬闯**。
        """
        try:
            p = self.profile_for(acct)
        except ProfileError as e:
            return LoginOutcome(None, reason=f"profile_unavailable:{e}")
        if acct.id not in self._prepared_login:
            if not await self.prepare_login(acct):
                return LoginOutcome(None, reason="login_form_not_found")
            ime_ok = self._prepared_login.pop(acct.id)
        else:
            self._prepared_login.pop(acct.id)
            # WAIT_PASSWORD 可能停留很久；填凭据前重新读回 IME，不重复拉起/强停。
            ime_ok = await self.ensure_ime(acct, p)
        verdict = await self._login_verdict(acct, p, once=True)
        if verdict is not None and verdict.result == "running":
            return verdict                                                        # 免登命中
        if not await self._fill_login(acct, p, login_account, secret, ime_ok):     # ⑩
            return LoginOutcome(None, reason="login_form_not_found")
        out = await self._login_verdict(acct, p)                                   # ⑪
        return out if out is not None else LoginOutcome(None, reason="login_timeout")

    async def discover_self_uid(self, acct: Account, p: Optional[Profile] = None) -> Optional[str]:
        """Read the APK's current login identity, never infer it from database mtime.

        Last_Login.xml/uin was verified on the running Qidian APK. A retained WAL
        from another account is not evidence of the current login. Unknown or
        malformed identity stays unknown; the presence caller also verifies the
        native logged-in layout and unchanged foreground before trusting this UID.
        """
        import xml.etree.ElementTree as ET
        pkg = (p or self.profile_for(acct)).package
        path = f"/data/data/{pkg}/shared_prefs/Last_Login.xml"
        try:
            raw = await self._read_shell(acct, f"cat {shlex.quote(path)}")
            if len(raw) > 16384 or "<!DOCTYPE" in raw or "<!ENTITY" in raw:
                return None
            root = ET.fromstring(raw)
            if root.tag != 'map':
                return None
            values = [node.text for node in root if node.tag == 'string' and node.get('name') == 'uin']
            if len(values) != 1:
                return None
            uid = values[0]
            return uid if isinstance(uid,str) and uid.isascii() and uid.isdigit() and 5 <= len(uid) <= 20 else None
        except (ValueError, ET.ParseError):
            # Malformed identity is unknown. Read failures propagate so callers
            # can report the actual identity-read stage, without logging contents.
            return None

    # ------------------------------------------------------------------ 装配适配
    def login_probe_fn(self):
        """只读观察回调，与会输入凭据的 login_fn 分开装配。"""
        async def fn(row: dict[str, Any]) -> dict[str, Any]:
            acct = Account(id=row["id"], channel="qidian", state=row["state"], self_uid=row.get("self_uid"),
                           app_version=row.get("app_version") or row.get("runtime_app_version"))
            out = await self.probe_login(acct)
            return {"ready": out.result == "running", "self_uid": out.self_uid, "reason": out.reason,
                    "profile": out.evidence.get("profile"), "stage": out.evidence.get("stage")}
        return fn

    def prepare_login_fn(self):
        """包成 AccountService 的无凭据准备回调；不填账号密码、不点登录。"""
        async def fn(row: dict[str, Any]) -> None:
            acct = Account(id=row["id"], channel="qidian", state=row.get("state") or "starting",
                           self_uid=row.get("self_uid"), app_version=row.get("app_version"))
            if not await self.prepare_login(acct):
                raise RuntimeError("企点协议、登录界面或输入法尚未就绪")
        return fn

    def login_fn(self, on_self_uid: Optional[Callable[[str, str], None]] = None):
        """包成 ``accounts.LoginFn``:``(row, account, secret) -> 'running'|'bad_credential'|'WAIT_*'|None``。"""
        async def fn(row: dict[str, Any], account: Optional[str], secret: Optional[str]) -> Optional[str]:
            channel = row.get("channel") or "qidian"
            if channel != "qidian":                       # 同一个 login_fn 挂在 AccountService 上,只认企点
                return None
            acct = Account(id=row["id"], channel=channel, state=row.get("state") or "logging_in",
                           self_uid=row.get("self_uid"), app_version=row.get("app_version"))
            out = await self.login(acct, account, secret)
            if out.result != "running" or not out.reason:
                log.info("企点登录判定 account=%s result=%s reason=%s", acct.id, out.result, out.reason)
            if out.self_uid and on_self_uid is not None:
                on_self_uid(acct.id, out.self_uid)
            return out.result
        return fn

    # ------------------------------------------------------------------ 登录(05 §2.1.1 ⑥~⑪)
    async def prepare_login(self, acct: Account) -> bool:
        """无凭据执行 ⑥~⑧；协议处理和重启后的界面读回都通过才缓存就绪。"""
        self._prepared_login.pop(acct.id, None)
        p = self.profile_for(acct)
        timeout_s = max(0.1, p.timeout("login_s", 90.0))
        deadline_ms = self._clock() + int(timeout_s * 1000)
        try:
            async with asyncio.timeout(timeout_s):
                if not await self.ensure_ime(acct, p):
                    return False
                await self._launch(acct, p)
                if not await self._wait_login_ready(acct, p, deadline_ms=deadline_ms, allow_consent=True):
                    return False
                # 首启 MSF 必须在协议已消失之后重新初始化(05 §2.1.1 ⑧)。
                await self._shell(acct, f"am force-stop {p.package}")
                await self._launch(acct, p)
                if not await self._wait_login_ready(acct, p, deadline_ms=deadline_ms, allow_consent=False):
                    return False
        except asyncio.TimeoutError:
            return False
        self._prepared_login[acct.id] = True
        return True

    async def _wait_login_ready(self, acct: Account, p: Profile, *, deadline_ms: int, allow_consent: bool) -> bool:
        """只从控件树确认协议消失及真实表单/主界面；最多点击一次协议和重新登录入口。"""
        consent_clicked = relogin_clicked = False
        while self._clock() < deadline_ms:
            nodes = await self._optional_nodes(acct, p)
            if find_node(nodes, p.anchor("agree_button")) is not None:
                if not allow_consent:
                    return False                         # 重启后仍有协议，不能继续点或假报就绪。
                if not consent_clicked:
                    if not await self._tap_anchor(acct, p, "agree_button", nodes):
                        return False
                    consent_clicked = True
            elif (find_node(nodes, p.anchor("main_marker")) is not None
                  or all(find_node(nodes, p.anchor(key)) is not None
                         for key in ("login_account", "login_password", "login_submit"))):
                return True
            elif not relogin_clicked and find_node(nodes, p.anchor("relogin_button")) is not None:
                if not await self._tap_anchor(acct, p, "relogin_button", nodes):
                    return False
                relogin_clicked = True
            await self._sleep(max(0.1, p.timeout("poll_interval_s", 1.0)))
        return False

    async def _fill_login(self, acct: Account, p: Profile, login_account: Optional[str], secret: Optional[str],
                          ime_ok: bool) -> bool:
        """⑩ 定位账号框/密码框 → ADBKeyboard 输入 → 点登录。控件缺失 ⇒ False(不盲点、不乱打字)。"""
        if not ime_ok:
            log.warning("ADBKeyboard 未成为默认输入法(account=%s),账密无法可靠输入", acct.id)
            return False
        try:
            nodes = await self._dump(acct, p)
        except ValueError as e:
            log.warning("登录页控件树不可得(account=%s):%s", acct.id, e)
            return False
        if find_node(nodes, p.anchor("relogin_button")) is not None:               # 被踢后的「重新登录」路径
            await self._tap_anchor(acct, p, "relogin_button", nodes)
            try:
                nodes = await self._dump(acct, p)
            except ValueError:
                return False
        if find_node(nodes, p.anchor("agree_button")) is not None:
            return False                                   # 等密码期间协议重新覆盖表单，也不能向底层控件填密。
        if find_node(nodes, p.anchor("login_account")) is None or find_node(nodes, p.anchor("login_password")) is None:
            return False
        if login_account:
            await self._tap_anchor(acct, p, "login_account", nodes)
            await self._clear_text(acct, p)
            await self._input_text(acct, p, login_account)
        await self._tap_anchor(acct, p, "login_password", nodes)
        await self._clear_text(acct, p)
        await self._input_text(acct, p, secret or "")
        if not await self._tap_anchor(acct, p, "login_submit", nodes):   # 同一屏的控件用同一棵树,不重复 dump
            return False
        # [实测 2026-10-10 企点 6.9.7] 登录页底部「我已阅读并同意…」未勾选时,点「登录」会再弹一次
        # 「请阅读并同意相关协议」(取消/同意,与 ⑦ 同一套 dialogRightBtn)。不点掉它表单就永远停住、⑪ 只会超时。
        # 与 ⑦ 同样只允许点一次;验证码/设备锁等其它弹窗不在此处理,仍由 ⑪ 的 markers 交人。
        try:
            after = await self._dump(acct, p)
        except ValueError:
            return True
        if find_node(after, p.anchor("agree_button")) is not None:
            await self._tap_anchor(acct, p, "agree_button", after)
        return True

    async def probe_login(self, acct: Account) -> LoginOutcome:
        """只读观察手工登录；不启动应用、切 IME、填框或调用密码登录。"""
        p, selection = pick_profile(self.profiles, acct.app_version)
        if p is None:
            return LoginOutcome(None, reason="profile_unavailable", evidence={"stage": "profile"})
        stage = "foreground"
        try:
            async with asyncio.timeout(15):
                focus = _FOCUS_RE.search(await self._read_shell(acct, "dumpsys window"))
                if not focus or focus[1] != p.package or not re.search(p.activities.get("main", r"(?!)"), focus[2]):
                    return LoginOutcome(None, reason="foreground_not_main")
                stage = "ui"
                try:
                    nodes = parse_ui_xml(await self._dump_xml(acct, read_only=True))
                except Exception:
                    nodes = None
                if nodes is None:
                    stage = "activity_structure"
                    top = await self._read_shell(acct, "dumpsys activity top")
                    if not _postlogin_activity_visible(top, f"{focus[1]}/{focus[2]}", p):
                        return LoginOutcome(None, reason="main_ui_unverified")
                else:
                    marker_id = p.anchor("main_marker").get("id")
                    # 已取得 XML 时，以它为准，绝不拿 fallback 覆盖明确的登录/验证页。
                    if not marker_id or not marker_id.startswith(p.package + ":id/") or not any(n.rid == marker_id for n in nodes):
                        return LoginOutcome(None, reason="main_ui_unverified")
                    if any(find_node(nodes, p.anchor(key)) is not None
                           for key in ("agree_button", "login_account", "login_password", "relogin_button")):
                        return LoginOutcome(None, reason="login_ui_visible")
                    blob = "\n".join(n.text + "\u0000" + n.desc for n in nodes)
                    if any(word in blob for key in ("sms", "captcha", "device_confirm", "bad_credential")
                           for word in p.markers.get(key, [])):
                        return LoginOutcome(None, reason="verification_ui_visible")
                stage = "identity"
                uid = await self.discover_self_uid(acct, p)
                if uid is None:
                    return LoginOutcome(None, reason="self_uid_unavailable", evidence={"stage": stage})
                # 读取元数据期间若切到其它窗口，旧画面不能用于宣布当前已登录。
                stage = "foreground_recheck"
                final_focus = _FOCUS_RE.search(await self._read_shell(acct, "dumpsys window"))
                if not final_focus or final_focus.groups() != focus.groups():
                    return LoginOutcome(None, reason="foreground_changed")
                return LoginOutcome("running", self_uid=uid, evidence={
                    "source": "readonly_ui",
                    "profile": {"selection": selection, "version": p.version, "app_version": acct.app_version},
                })
        except Exception:
            return LoginOutcome(None, reason="login_probe_unavailable", evidence={"stage": stage})

    async def send(self, acct: Account, native_id: str, text: str) -> SendOutcome:
        epoch = self._store.native_identity(acct.id) if hasattr(self._store, "native_identity") else None
        def valid():
            return epoch is None or self._store.native_identity(acct.id) == epoch
        try:
            async with self.writers.writing(serial_of(acct.id), valid=valid):
                return await self._send(acct, native_id, text)
        except WriterChanged:
            return SendOutcome(False, reason="qidian_writer_changed_check_draft")

    async def send_text(self, acct: Account, native_id: str, text: str) -> bool:
        """``QidianAdapter`` 的 ``SendFn``。失败原因只落日志 —— 契约的返回值就是 bool。"""
        out = await self.send(acct, native_id, text)
        if not out.ok:
            log.error("企点发送未执行(account=%s native_id=%s):%s %s", acct.id, native_id, out.reason, out.evidence or "")
        return out.ok
