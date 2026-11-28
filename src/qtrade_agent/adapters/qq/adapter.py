"""QQ 适配器(M2.5)—— 规格:docs/02 §2.2.3 ``adapters`` 契约与 ``qq`` 行、§2.8.1 QQ 入库路径、docs/06 §2.9.1/§2.9.2/§2.9.4/§2.12 QQ 各条。

四件事:
1. **推型入库**:``on_message`` → ``normalize.to_message`` → ``store.ingest``(与出向同一入口,先 upsert ``sessions`` 再写 ``messages``,R6-16)
   → ``events.emit('message')``。接收回调**只做入库与发事件、不做写动作**(02 §2.2.3 并发条)。
2. **发送与读回确认**:``send_group_msg``/``send_private_msg`` → OneBot 回 ``message_id`` → ``get_msg`` 存在 ⇒ 把出向 ``SENDING`` 行
   绑 ``ext_msg_id``、置 ``DELIVERED``、``confirmed_by='get_msg'``(06 §2.12 QQ 行)。绑定走 ``store.ingest`` 的
   「入向撞到自己发的 ⇒ 合并」这一支(``store._confirmed_by_for('onebot') == 'get_msg'``),不另开写路径。
   限速(``MIN_SEND_INTERVAL``)按 02 §2.2.3 在 ``bus`` 里,本适配器不重写。
3. **撤回**:``notice.group_recall``/``friend_recall`` ⇒ 标记不删(06 §2.9.4),按原行 ``ts`` 重放 ingest 打 ``revoked``。
4. **掉线重连补历史**:传输层重连后按 ``[adapters.qq] history_backfill_on_reconnect``(默认 50)补 ``cursors`` 之后的(02 §2.8.1 P-13)。

🔴 **不做自动重登(D-2)**:``start()`` 只建连/挂 hook、不阻塞到登录;运行期发现未登录只经 ``get_state`` 报 ``login_required``,
由人重新走 05 §2.3 的登录流。WS 重连是传输层的事,不是账号重登。
"""
from __future__ import annotations
import asyncio
import time
from typing import Any, Callable, Optional
from ...config import AgentConfig
from ...events import Events
from ...models import Command, CommandError, CommandResult, Message, Session
from ...store import Store
from ..base import Account
from .config import QQAdapterConfig
from .normalize import action_for, split_session, ext_msg_id, message_seq_of, native_id_of, to_message
from .onebot import OneBotClient, OneBotClosed, OneBotError, OneBotTransport
from .sessions import QQSession, QQSessions, SEQ_OFFSET, default_transport_factory, seq_of, log
import json
from ...store.store import CursorUpdate

RECALL_NOTICES = ("group_recall", "friend_recall")

CAPABILITIES = frozenset({"get_state", "list_sessions", "read_messages", "send_text"})
"""= ``capabilities/*.json`` 目录里 ``channels['qq'] == 'supported'`` 的全部 op(R6-57 ⑧:Account 静态集 = 目录 × supported)。
对账由 ``tests/test_qq_adapter.py::test_capabilities_match_catalog`` 守。"""

def _failure(trace_id, code, message, **detail):
    return CommandResult(ok=False, code=code, trace_id=trace_id, source="onebot", error=CommandError(message, **detail))

class QQAdapter(QQSessions):
    channel = "qq"
    capabilities = CAPABILITIES

    def __init__(self, *, store: Store, events: Events, cfg: AgentConfig, qq_cfg: Optional[QQAdapterConfig] = None,
                 transport_factory: Callable[[Account], OneBotTransport] = default_transport_factory,
                 access_token_for: Optional[Callable[[Account], Optional[str]]] = None,
                 clock: Callable[[], int] = lambda: int(time.time() * 1000)):
        self.store, self.events, self.cfg = store, events, cfg
        self.qq = qq_cfg or QQAdapterConfig()
        self._transport_factory = transport_factory
        self._access_token_for = access_token_for or (lambda acct: None)
        self.clock = clock
        self._sessions: dict[str, QQSession] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}

    async def _start_session(self, acct: Account) -> None:
        row = self.store.get_account_full(acct.id)
        if (not row or row.get("channel") != "qq" or row.get("deleted_ms") or not row.get("enabled", True)
                or row.get("self_uid") != acct.self_uid):
            log.info("QQ ignored stale start account=%s", acct.id)
            return
        previous = self._sessions.get(acct.id)
        if previous is not None:
            epoch = self.store.native_identity(acct.id).get("epoch", 0)
            if (previous.acct.self_uid == acct.self_uid
                    and (previous.native_identity is None or previous.native_identity == (acct.self_uid, epoch))):
                return
            self._sessions.pop(acct.id)
            await previous.client.close()
        client = OneBotClient(self.ws_url_for(acct), transport=self._transport_factory(acct), cfg=self.qq,
                              access_token=self._access_token_for(acct), clock=self.clock,
                              on_event=lambda frame: self._on_event(session, frame),
                              on_reconnect=lambda: self._backfill_session(session))
        session = QQSession(acct=acct, client=client)
        self._sessions[acct.id] = session
        acct.extra["_qq_session_generation"] = session.generation
        self._session_identity(session)
        await client.start()
        if not acct.extra.get("login_pending"):
            try:
                await self._backfill_session(session)
            except Exception:
                log.exception("QQ 连接后补历史失败 account=%s", acct.id)

    # ------------------------------------------------------------------ execute(除 send_* 以外)
    async def execute(self, acct: Account, cmd: Command) -> CommandResult:
        tid = cmd.trace_id or ""
        if cmd.op == "get_state":
            state = await self.get_state(acct)
            return CommandResult(ok=True, code="OK", trace_id=tid, source="onebot",
                                 data={"state": state, "state_code": acct.state_code, "self_uid": acct.self_uid})
        if cmd.op == "list_sessions":
            from ...api.serialize import session_view
            rows = self.store.list_sessions(account_id=acct.id, keyword=cmd.args.get("keyword"),
                                            limit=int(cmd.args.get("limit") or 100))
            return CommandResult(ok=True, code="OK", trace_id=tid, source="onebot", data={"data": [session_view(r) for r in rows]})
        if cmd.op == "read_messages":
            from ...api.serialize import message_view
            native, _ = split_session(acct.id, cmd.args["session"])
            rows = self.store.list_messages(acct.id, session_id=f"{acct.id}:{native}", limit=int(cmd.args.get("limit") or 100))
            return CommandResult(ok=True, code="OK", trace_id=tid, source="onebot", data={"items": [message_view(r) for r in rows]})
        if cmd.op == "screenshot":
            # 主文档 B.2 能力矩阵 `➖` = 该通道无此概念:napcat 容器没有画面(QQ 走 OneBot 协议,不走 redroid 画面流)
            return _failure(tid, "NOT_APPLICABLE", "QQ 通道无画面(napcat 容器不是 redroid)", reason="no_screen")
        return _failure(tid, "UNSUPPORTED", f"qq 不支持 {cmd.op}")

    # ------------------------------------------------------------------ send(内含读回确认)
    async def send(self, acct: Account, cmd: Command) -> CommandResult:
        """02 §2.2.3:``send`` 内含读回确认与「先查是否已发」(企点那条例外**不适用 QQ**——QQ 的读回不依赖 ``poll``)。"""
        tid = cmd.trace_id or ""
        sess = self._sessions.get(acct.id)
        if sess is None or not sess.client.connected:
            return _failure(tid, "NOT_READY", "OneBot 连接未建立", reason="onebot_unreachable", retryable=True)
        identity = self._session_identity(sess, acct)
        if identity is None:
            return _failure(tid, "NOT_READY", "QQ 当前账号来源不唯一或已变化", reason="qq_identity_changed")
        native, kind = split_session(acct.id, cmd.args["session"])
        action, params = action_for(native, kind, cmd.args["text"])
        try:
            info = await sess.client.call_action("get_login_info")
        except (OneBotClosed, OneBotError):
            return _failure(tid, "NOT_READY", "QQ 原生身份暂不可核验", reason="qq_identity_unavailable", retryable=True)
        if (self._session_identity(sess, acct) != identity or not isinstance(info, dict)
                or isinstance(info.get("user_id"), bool) or str(info.get("user_id")) != identity[0]):
            return _failure(tid, "NOT_READY", "QQ 原生账号身份已变化", reason="qq_identity_changed")
        try:
            data = await sess.client.call_action(action, params)
        except (OneBotClosed, OneBotError) as e:
            return _failure(tid, "SEND_FAILED", f"{action} 失败:{e}", retryable=True)
        message_id = data.get("message_id") if isinstance(data, dict) and data else None
        if message_id is None:
            return _failure(tid, "SEND_FAILED", f"{action} 未返回 message_id", retryable=True)
        confirmed = (self._session_identity(sess, acct) == identity
                     and await self._readback(sess, native, kind, int(message_id), trace_id=cmd.trace_id))
        # 不论读回成没成都返回 ok —— 确认由 bus 在 [bus] confirm_timeout_qq_ms 内看出向行状态(读不到 ⇒ UNCONFIRMED)
        return CommandResult(ok=True, code="OK", trace_id=tid, source="onebot",
                             data={"native_id": native, "message_id": message_id, "confirmed": confirmed})

    async def confirm_probe(self, acct: Account, cmd: Command) -> bool:
        """幂等 ``SENDING`` 态复核(02 §2.2.3:「QQ 可 ``get_msg``」)——先在**本库**找窗内同会话同 ``norm(text)`` 的已绑定出向行,
        拿它的 ``message_id`` 回 napcat 验一次是否真在。查不到行就判「没发出去」。"""
        native, _ = split_session(acct.id, cmd.args["session"])
        row = self.store.find_out_by_text(acct.id, f"{acct.id}:{native}", cmd.args["text"],
                                          self.cfg.bus.out_merge_window_s * 1000, cmd.submitted_at_ms or self.clock())
        if row is None or not row.get("ext_msg_id"):
            return False
        sess = self._sessions.get(acct.id)
        if sess is None or not sess.client.connected:
            return True                             # 本库已有绑定好的出向行 = 上次确实发出去了;连不上 napcat 不改这个事实
        identity = self._session_identity(sess, acct)
        if identity is None:
            return False
        try:
            data = await sess.client.call_action("get_msg", {"message_id": int(str(row["ext_msg_id"]).rsplit(":", 1)[1].split("#")[0])})
        except (OneBotClosed, OneBotError, ValueError):
            return True
        return bool(data) and self._session_identity(sess, acct) == identity

    async def poll(self, acct: Account, *, only_sessions: Optional[list[str]] = None) -> None:
        """推型通道为空实现(02 §2.2.3 协议注释)。QQ 的入库靠 ``on_message`` 推,不靠轮询。"""
        return None

    # ------------------------------------------------------------------ 事件回调(在连接 task 里跑)
    async def _on_event_by_id(self, account_id: str, frame: dict[str, Any]) -> None:
        sess = self._sessions.get(account_id)
        if sess is not None:
            await self._on_event(sess, frame)

    async def _on_event(self, sess: QQSession, frame: dict[str, Any]) -> None:
        if self._sessions.get(sess.acct.id) is not sess:
            return
        row = self.store.get_account_full(sess.acct.id)
        if not row or row.get("deleted_ms") or not row.get("enabled", True):
            return
        post = frame.get("post_type")
        sess.events_seen[str(post)] = sess.events_seen.get(str(post), 0) + 1
        if sess.acct.extra.get("login_pending") and post != "meta_event":
            return                  # 身份确认完成前，不能把扫码者的消息写进指定账号。
        identity = self._session_identity(sess)
        if not sess.acct.extra.get("login_pending") and (identity is None or
                ("self_id" in frame and not self._event_identity_matches(frame, identity[0]))):
            return
        if post in ("message", "message_sent"):
            self._ingest_event(sess, frame)
            return
        if post == "notice" and frame.get("notice_type") in RECALL_NOTICES:
            self._revoke(sess, frame)
            return
        if post == "meta_event":
            # 06 §2.9.3:``cursors(owner='qqNN', kind='ws_last_event').value_int = last_event_ms``,只用于监控「多久没事件了」,不做拉取
            self.store.cursor_set(sess.acct.id, "ws_last_event", self.clock())

    def _ingest_event(self, sess: QQSession, event: dict[str, Any]) -> None:
        identity = self._session_identity(sess)
        if identity is None or not self._event_identity_matches(event, identity[0]):
            return
        # 02 §2.8 raw 落盘本期未接,先原样带在行上
        raw_ref = json.dumps(event, ensure_ascii=False) if self.cfg.messages.raw_payload else None
        try:
            msg = to_message(sess.acct.id, event, self_uid=sess.acct.self_uid, self_nick=sess.acct.self_nick, raw_ref=raw_ref)
        except ValueError as e:
            log.warning("QQ 事件无法归一化(丢弃)account=%s: %s", sess.acct.id, e)
            return
        seq = message_seq_of(event)
        cursor = None
        if seq is not None:
            cur = self.store.cursor_get(sess.acct.id, f"onebot_seq:{msg.session.native_id}")
            cursor = CursorUpdate(sess.acct.id, f"onebot_seq:{msg.session.native_id}",
                                  max(seq, cur.value_int or 0) if cur else seq,
                                  native_account_uid=identity[0])
        self._ingest(sess, msg, cursor_update=cursor)

    def _ingest(self, sess: QQSession, msg: Message, *, cursor_update=None) -> tuple[bool, bool]:
        identity = self._session_identity(sess)
        if identity is None:
            return False, False
        msg._native_account_uid = identity[0]
        inserted, changed, _ = self.events.ingest_batch([msg], cursor_update, now_ms=self.clock(),
            late_after_s=self.cfg.messages.late_after_s)[0]
        if inserted or changed:
            sess.ingested += 1
        return inserted, changed

    # ------------------------------------------------------------------ 撤回(06 §2.9.4:标记不删)
    def _revoke(self, sess: QQSession, event: dict[str, Any]) -> None:
        try:
            native, kind = native_id_of(message_type="group" if event.get("group_id") is not None else "private",
                                        group_id=event.get("group_id"), user_id=event.get("user_id"))
        except ValueError as e:
            log.warning("QQ 撤回通知缺会话标识(丢弃)account=%s: %s", sess.acct.id, e)
            return
        ext = ext_msg_id(native, event.get("message_id"))
        row = self._find_family_row(sess.acct.id, ext)
        if row is None:
            # 我们没这条消息(装机前发的 / 已过保留期):不臆造行,只记一笔(06 §2.9.4「不臆造」同款态度)
            log.info("QQ 撤回通知对应的消息不在库里,跳过 account=%s ext=%s", sess.acct.id, ext)
            return
        msg = Message(account_id=sess.acct.id, channel="qq", session=Session(sess.acct.id, native, kind, name=""),
                      dir=row["dir"], type=row["type"], text=None, ts_ms=int(row["ts_ms"]), source="onebot",
                      ext_msg_id=row["ext_msg_id"], dedup_kind="native", sender_id=row["sender_id"], sender_name=row["sender_name"],
                      self=bool(row["is_self"]), state=row["state"] or "DELIVERED", revoked=True,
                      revoked_ms=int(event.get("time") or 0) * 1000 or self.clock(),
                      revoked_by=(None if event.get("operator_id") is None else str(event["operator_id"])))
        self._ingest(sess, msg)

    def _find_family_row(self, account_id: str, ext: str) -> Optional[dict[str, Any]]:
        """与 ``store._ingest_one`` QQ 支同一口径:同键族(原行 + 已有 ``#n`` 行)里取 ``ts`` 最大的一行(06 §2.9.2 R6-51)。"""
        r = self.store.con.execute(
            "SELECT * FROM messages WHERE account_id=? AND (ext_msg_id=? OR ext_msg_id LIKE ?) AND " + self.store._current_identity_sql() + " ORDER BY ts_ms DESC, rowid DESC LIMIT 1",
            (account_id, ext, ext + "#%")).fetchone()
        return dict(r) if r else None

    async def _readback(self, sess: QQSession, native_id: str, kind: str, message_id: int,
                        *, trace_id: Optional[str] = None) -> bool:
        """06 §2.12 QQ 行:``get_msg`` 存在 ⇒ **直接绑定该行** ``ext_msg_id``、``DELIVERED``、``confirmed_by='get_msg'``。

        🔴 「该行」= **本指令的 `SENDING` 行**,入口是 ``store.bind_out_by_trace_id``(rulings R6-58 (g))——
        QQ 是三通道里唯一手里有**确定** ``message_id`` 的,走 ``store.ingest`` 的模糊合并(fingerprint /
        同会话同 ``norm(text)`` + 时间窗)是把确定性降级:``capture_text=false`` 且出向行 ``ts`` 与
        ``get_msg.time`` 跨秒时两支判据都不成立 ⇒ 该行恒 ``UNCONFIRMED``。
        拿不到 ``trace_id``(不经总线的直调)才退回 ``ingest`` 合并支。
        """
        identity = self._session_identity(sess)
        if identity is None:
            return False
        try:
            data = await sess.client.call_action("get_msg", {"message_id": message_id})
        except (OneBotClosed, OneBotError) as e:
            log.info("QQ get_msg 读回未成(留给 bus 判 UNCONFIRMED)account=%s message_id=%s: %s", sess.acct.id, message_id, e)
            return False
        if (not isinstance(data, dict) or not data or self._session_identity(sess) != identity
                or ("self_id" in data and not self._event_identity_matches(data, identity[0]))):
            return False
        if trace_id:
            target = self.store.con.execute(
                "SELECT account_id, identity_epoch FROM messages WHERE trace_id=? AND dir='out' LIMIT 1",
                (trace_id,)).fetchone()
            if target is not None and (target["account_id"] != sess.acct.id or target["identity_epoch"] != identity[1]):
                return False
            from ...mail.delivery import plan_for
            frames = []
            bound = self.store.bind_out_by_trace_id(trace_id, ext_msg_id(native_id, message_id), "get_msg",
                plan=plan_for(self.store, late_after_s=self.cfg.messages.late_after_s), committed_frames=frames)
            if bound is not None:
                self.events.publish_committed(frames)
                return True
        event = dict(data)
        event.setdefault("post_type", "message_sent")
        event.setdefault("self_id", sess.acct.self_uid)
        event.setdefault("message_type", kind)
        event["message_id"] = message_id
        self._fill_session_fields(event, native_id, kind)
        msg = to_message(sess.acct.id, event, self_uid=sess.acct.self_uid, self_nick=sess.acct.self_nick)
        msg.dir, msg.self, msg.state = "out", True, "DELIVERED"
        inserted, changed = self._ingest(sess, msg)
        return changed or inserted
