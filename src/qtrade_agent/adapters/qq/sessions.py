from __future__ import annotations
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Optional
from ..base import Account
from .config import GET_STATE_CACHE_MS
from .onebot import OneBotClient, OneBotClosed, OneBotError, OneBotTransport, WebsocketsTransport, ws_url
from ...store.store import CursorUpdate
from .normalize import history_action_for, is_self_event, message_seq_of, to_message

log = logging.getLogger("qtrade.adapters.qq.adapter")

SEQ_OFFSET = 2                  # 00 §6:account_id = {qd|qq|wx}{NN},序号从第 3 个字符起

def seq_of(account_id: str) -> int:
    return int(account_id[SEQ_OFFSET:])


@dataclass
class QQSession:
    """02 §2.2.3 内部状态:每账号一个 ``AdapterSession``(连接/hook 句柄 + 最近 ``get_state`` 缓存 ≤2 s)。"""
    acct: Account
    client: OneBotClient
    state_cache: Optional[tuple[int, str]] = None       # (算出的时刻 ms, state)
    ingested: int = 0
    backfilled: int = 0
    events_seen: dict[str, int] = field(default_factory=dict)
    native_identity: Optional[tuple[str, int]] = None
    generation: object = field(default_factory=object, repr=False)
    closing: bool = False


def default_transport_factory(acct: Account) -> OneBotTransport:
    """真实现:``websockets``(02 §2.2 技术选型)。开发容器里**一律注入 ``FakeOneBot``**,绝不连真 napcat(SKILL §4 禁区)。"""
    return WebsocketsTransport()

class QQSessions:
    # ------------------------------------------------------------------ 生命周期
    def session_of(self, account_id: str) -> Optional[QQSession]:
        session = self._sessions.get(account_id)
        return session if session is not None and not session.closing else None

    def ws_url_for(self, acct: Account) -> str:
        """00 §3 / 02 §2.2.4 端口推导:``ws = 16100 + NN``(不查表、不随机)。"""
        from ...runtime import port_plan
        return ws_url(port_plan("qq", seq_of(acct.id))["ws"])

    async def start(self, acct: Account) -> None:
        """建连 + 挂 hook,**不阻塞到登录**(02 §2.2.3)。同一身份的已建连会话幂等返回。"""
        async with self._session_locks.setdefault(acct.id, asyncio.Lock()):
            await self._start_session(acct)

    async def stop(self, acct: Account, *, graceful: bool) -> None:
        requested_generation = acct.extra.get("_qq_session_generation")
        async with self._session_locks.setdefault(acct.id, asyncio.Lock()):
            sess = self._sessions.get(acct.id)
            if (sess is not None and (requested_generation is None or requested_generation is sess.generation)
                    and (acct.self_uid is None or acct.self_uid == sess.acct.self_uid)):
                await self._close_session_locked(acct.id, sess)

    async def _close_session_locked(self, aid: str, session: QQSession) -> None:
        session.closing = True
        await session.client.close()
        self._sessions.pop(aid)

    async def close(self) -> None:
        async def close_session(aid, session):
            async with self._session_locks.setdefault(aid, asyncio.Lock()):
                if self._sessions.get(aid) is session:
                    await self._close_session_locked(aid, session)

        results = await asyncio.gather(
            *(close_session(aid, session) for aid, session in self._sessions.items()),
            return_exceptions=True,
        )
        if any(isinstance(result, BaseException) for result in results):
            raise RuntimeError("QQ_SESSIONS_CLOSE_FAILED")

    def _session_identity(self, sess: QQSession, acct: Optional[Account] = None) -> Optional[tuple[str, int]]:
        """Only the current connection for the unique active native identity may read or write."""
        if self.session_of(sess.acct.id) is not sess or sess.acct.extra.get("login_pending"):
            return None
        uid = sess.acct.self_uid
        if not uid or (acct is not None and (acct.id != sess.acct.id or acct.self_uid != uid)):
            return None
        matches = [row for row in self.store.list_accounts(channel="qq")
                   if row.get("enabled", True) and not row.get("deleted_ms")
                   and row.get("state") in ("running", "degraded") and row.get("self_uid") == uid]
        if len(matches) != 1 or matches[0]["id"] != sess.acct.id:
            return None
        identity = uid, self.store.native_identity(sess.acct.id).get("epoch", 0)
        if sess.native_identity is None:
            sess.native_identity = identity
        return identity if sess.native_identity == identity else None

    @staticmethod
    def _event_identity_matches(event: dict[str, Any], uid: str) -> bool:
        value = event.get("self_id")
        return not isinstance(value, bool) and isinstance(value, (str, int)) and str(value) == uid

    # ------------------------------------------------------------------ get_state
    async def get_state(self, acct: Account) -> str:
        """00 §8.1 状态。连不上 / 查不到就**沿用库里的状态**——掉线判定归 04 H08(``health.py``),适配器不擅自改状态(D-2)。"""
        sess = self.session_of(acct.id)
        if sess is None:
            return acct.state
        identity = self._session_identity(sess, acct)
        if identity is None:
            row = self.store.get_account_full(acct.id)
            return row["state"] if row and row["state"] not in ("running", "degraded") else "login_required"
        now = self.clock()
        if sess.state_cache is not None and now - sess.state_cache[0] < GET_STATE_CACHE_MS:
            return sess.state_cache[1]
        state = acct.state
        try:
            status = await sess.client.call_action("get_status")
            if isinstance(status, dict) and status.get("online") is False:
                state = "login_required"
            elif isinstance(status, dict) and status.get("online") is True:
                info = await sess.client.call_action("get_login_info")
                state = ("running" if isinstance(info, dict) and not isinstance(info.get("user_id"), bool)
                         and str(info.get("user_id")) == identity[0] else "login_required")
        except (OneBotClosed, OneBotError) as e:
            log.info("QQ get_state 未取到(沿用 %s)account=%s: %s", acct.state, acct.id, e)
        if self._session_identity(sess, acct) != identity:
            return "login_required"
        sess.state_cache = (now, state)
        return state

    # ------------------------------------------------------------------ 掉线重连补历史(02 §2.8.1 P-13)
    @staticmethod
    def _fill_session_fields(event: dict[str, Any], native_id: str, kind: str) -> None:
        event.setdefault("message_type", kind)
        if kind == "group":
            event.setdefault("group_id", int(native_id[2:]))
        else:
            event.setdefault("user_id", int(native_id))
            if is_self_event(event):
                event.setdefault("target_id", int(native_id))

    async def backfill(self, acct: Account) -> int:
        """重连后补 ``cursors`` 之后的历史,每会话最多 ``history_backfill_on_reconnect`` 条(默认 50;``0`` = 关)。

        补拉行的 ``received_ms`` 自然晚于 ``ts_ms``(02 §2.8.1 原话);撤回由后续 ``revoked`` 更新覆盖。
        """
        sess = self.session_of(acct.id)
        if sess is None or self._session_identity(sess, acct) is None:
            return 0
        return await self._backfill_session(sess)

    async def _backfill_session(self, sess: QQSession) -> int:
        identity = self._session_identity(sess)
        n = self.qq.history_backfill_on_reconnect
        if identity is None or n <= 0:
            return 0
        acct = sess.acct
        total = 0
        targets = {row["native_id"]: (row["kind"], "") for row in self.store.list_sessions(account_id=acct.id, limit=1000)}
        for native, kind, name in await self._recent_targets(sess):
            prev = targets.get(native)
            if prev is None:
                targets[native] = (kind, name)
            elif name and not prev[1]:
                targets[native] = (prev[0], name)
        for native, (kind, name) in targets.items():
            if self._session_identity(sess) != identity:
                return total
            cur = self.store.cursor_get(acct.id, f"onebot_seq:{native}")
            since = cur.value_int if cur else None
            action, params = history_action_for(native, kind, n)
            try:
                data = await sess.client.call_action(action, params)
            except (OneBotClosed, OneBotError) as e:
                log.info("QQ 补历史未成 account=%s session=%s: %s", acct.id, native, e)
                continue
            if self._session_identity(sess) != identity:
                return total
            rows = data.get("messages") if isinstance(data, dict) else data
            top = since
            messages = []
            for ev in (rows or []):
                if not isinstance(ev, dict):
                    continue
                ev.setdefault("self_id", identity[0])
                if not self._event_identity_matches(ev, identity[0]):
                    continue
                self._fill_session_fields(ev, native, kind)
                seq = message_seq_of(ev)
                if since is not None and seq is not None and seq <= since:
                    continue                                    # 只补水位之后的
                try:
                    msg = to_message(acct.id, ev, self_uid=acct.self_uid, self_nick=acct.self_nick)
                except ValueError as e:
                    log.warning("QQ 补历史行无法归一化(跳过)account=%s: %s", acct.id, e)
                    continue
                msg._native_account_uid = identity[0]
                if name:
                    msg.session.name = name
                messages.append(msg)
                if seq is not None and (top is None or seq > top):
                    top = seq
            cursor = CursorUpdate(acct.id, f"onebot_seq:{native}", top, native_account_uid=identity[0]) if top is not None else None
            results = await self.events.ingest_batch_async(messages, cursor, now_ms=self.clock(),
                late_after_s=self.cfg.messages.late_after_s, native_scope=(acct.id, *identity))
            total += sum(1 for inserted, changed, _ in results if inserted or changed)
        sess.backfilled += total
        return total

    async def _recent_targets(self, sess: QQSession) -> list[tuple[str, str, str]]:
        """NapCat 最近会话。本地还没有会话时，消息中心否则是空的，和企点、微信不一样。"""
        try:
            data = await sess.client.call_action("get_recent_contact", {"count": 100})
        except (OneBotClosed, OneBotError):
            return []
        found: dict[str, tuple[str, str, str]] = {}
        for row in data if isinstance(data, list) else ():
            if not isinstance(row, dict) or (uin := row.get("peerUin")) is None:
                continue
            kind = "group" if str(row.get("chatType")) == "2" else "private"
            native = f"g_{uin}" if kind == "group" else str(uin)
            if native in found:
                continue
            label = str(row.get("remark") or row.get("peerName") or "").strip()
            found[native] = (native, kind, label)
        return list(found.values())
