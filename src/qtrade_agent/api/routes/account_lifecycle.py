from __future__ import annotations
import asyncio
from collections import Counter
from typing import Any, Optional

from .. import app as api
from ...adapters.base import Account
from ...adapters.qidian.contacts import list_private_contacts
from ...adapters.qidian.maindb import MainDbError
from ..auth import require_account
from ..http import (
    ApiError, JSONResponse, Request, Response, _error_body, _json_or_empty, account_write_body,
    authorize_account, read_authorized_json, reject_invalid,
)
from ..serialize import account_view


def action_response(result, *, allow_already=False):
    status = 200 if allow_already and result.get("already") else 202
    return JSONResponse(status_code=status, content={"ok": True, **result})


def register_switch(app, prefix, agent, _principal):
    # ------------------------------------------------------------------ #17 / #18 微信单槽切换(02 §3.4.1)
    @app.post(f"{prefix}/accounts/{{account_id}}/switch")
    async def switch_account(request: Request, account_id: str):
        """#17,级别 W。出参字面键集顶层平铺(R6-55):``{ok, holder_before, target, login_session_id}``。"""
        p, body = await account_write_body(_principal, request, account_id, _json_or_empty)
        return action_response(await agent.accounts.switch(account_id, body, actor=p.actor))

    @app.post(f"{prefix}/accounts/switch")
    async def switch_new_account(request: Request):
        """#18,级别 W;body ``{target:"new", confirm?:boolean=false}``。"""
        p, body = await read_authorized_json(request, _principal, "write", _json_or_empty)
        reject_invalid(body.get("target") != "new", "/target", "bad_target", "target 只接受 'new'")
        res = await agent.accounts.switch_new(body, actor=p.actor)
        request.state.account_id = res.get("target")
        return action_response(res)

# ------------------------------------------------------------------ accounts
def _acct_caps(agent, row: dict[str, Any]) -> list[str]:
    ad = agent.adapters.get(row["channel"])
    return sorted(ad.capabilities) if ad else []


def account_data(agent, row):
    return {"ok": True, "data": account_view(row, _acct_caps(agent, row))}


def register(app, prefix, agent, _principal):

    def active_account(request, account_id, level="read", *, channels=(), missing=None):
        p = _principal(request, level)
        require_account(p, account_id)
        row = agent.store.get_account_full(account_id)
        if row is None or row.get("deleted_ms") or (channels and row["channel"] not in channels):
            raise ApiError(404, "TARGET_NOT_FOUND", missing or f"账号不存在:{account_id}")
        return p, row

    @app.get(f"{prefix}/accounts/{{account_id}}")
    async def get_account(request: Request, account_id: str):
        _, row = active_account(request, account_id)
        request.state.account_id = account_id
        return account_data(agent, row)

    def _wechat_uplink_account(request, account_id, level):
        principal, row = active_account(request, account_id, level, channels=("wechat",), missing="微信账号不存在")
        request.state.account_id = account_id
        return principal, str(row.get("self_uid") or "")

    async def uplink_result(account_id, conflict_message, operation, *args):
        try:
            enabled = await asyncio.to_thread(operation, *args)
        except api.WechatUplinkConflict as exc:
            raise ApiError(409, "NOT_READY", conflict_message, reason=str(exc)) from None
        return {"ok": True, "account_id": account_id, "enabled": enabled}

    @app.get(f"{prefix}/accounts/{{account_id}}/wechat-uplink")
    async def get_wechat_uplink(request: Request, account_id: str):
        _wechat_uplink_account(request, account_id, "read")
        return await uplink_result(account_id, "当前微信身份已改变", api.confirmed_wechat_uplink, agent.store, account_id)

    @app.put(f"{prefix}/accounts/{{account_id}}/wechat-uplink")
    async def put_wechat_uplink(request: Request, account_id: str):
        principal, uid = _wechat_uplink_account(request, account_id, "admin")
        try:
            body = await request.json()
        except (UnicodeDecodeError, ValueError):
            body = None
        if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
            raise ApiError(400, "INVALID_ARGS", "enabled 必须是布尔值")
        def save():
            return api.wechat_uplink(agent.store, account_id, uid).save(body["enabled"], principal.actor)
        return await uplink_result(account_id, "当前微信身份的上行暂停仍受保护", save)

    @app.get(f"{prefix}/accounts/{{account_id}}/session-reset")
    async def get_account_session_reset(request: Request, account_id: str):
        """Read this account's shared session reset phase; never initiate a reset."""
        active_account(request, account_id, channels=("qidian", "wechat"), missing="当前采集账号不存在")
        request.state.account_id = account_id
        host = getattr(agent, "xunjia_v22_host", None)
        data = None
        if host is not None:
            try:
                data = await asyncio.to_thread(host.get_session_reset_status, account_id)
            except Exception:
                raise ApiError(503, "NOT_READY", "暂时无法读取会话同步状态", reason="session_reset_status_unavailable") from None
        if data is None:
            state = "not_connected" if host is None else "account_not_bound"
            data = {"available": False, "account_id": account_id, "connection_state": state, "reset": None}
        return {"ok": True, "data": data}

    @app.get(f"{prefix}/accounts/{{account_id}}/contacts")
    async def list_account_contacts(request: Request, account_id: str):
        """询价工作台通讯录。只读主库 Friends / QidianExternalInfo。未登录或主库打不开回 503,不回空列表冒充在线。"""
        _, row = active_account(request, account_id)
        if row["channel"] != "qidian":
            raise ApiError(404, "TARGET_NOT_FOUND", "只有企点账号有通讯录")
        request.state.account_id = account_id
        if row["state"] != "running" or not row.get("self_uid"):
            raise ApiError(503, "NOT_READY", "账号未登录,不能读通讯录", reason="login_required")
        seq = int(row["seq"])
        acct = Account(id=row["id"], channel="qidian", state=row["state"], self_uid=row.get("self_uid"),
                       extra={"adb_serial": row.get("adb_serial") or f"127.0.0.1:{16000 + seq}"})

        def read_rows() -> Optional[list]:
            # 主库读取走 adb(几秒级),放线程里跑;账号显式传,不碰轮询共用的 `_current_qidian_account`
            db = agent._maindb_for_uid(str(row["self_uid"]), acct)
            return db.list_contact_source_rows() if db.exists() else None

        try:
            src_rows = await asyncio.to_thread(read_rows)
        except Exception as e:              # adb 超时 / 子进程起不来 / 解码异常:同样是「主库暂不可读」,不冒 500
            if not isinstance(e, MainDbError):
                api.log.warning("读企点通讯录失败 account=%s: %s: %s", account_id, type(e).__name__, e)
            raise ApiError(503, "NOT_READY", "企点主库不可读", reason="maindb_unavailable") from e
        if src_rows is None:
            raise ApiError(503, "NOT_READY", "企点主库不可读", reason="maindb_unavailable")
        return {"ok": True, "data": list_private_contacts(src_rows)}
    # ------------------------------------------------------------------ 账号生命周期(02 §3.4.1 #2/#4/#5/#6/#7/#9/#10/#11/#19)
    IDEM_PREFIX = "idem.accounts."

    @app.post(f"{prefix}/accounts", status_code=201)
    async def create_account(request: Request, response: Response):
        p, body = await read_authorized_json(request, _principal, "write")
        key = body.get("idempotency_key")
        reject_invalid(not key or not isinstance(key, str) or len(key) > 128,
                       "/idempotency_key", "idempotency_key_required", "POST /accounts 必带 idempotency_key(≤128 字符)")
        prior = agent.store.settings_get(IDEM_PREFIX + key)
        if prior:
            row = agent.store.get_account_full(prior)
            return JSONResponse(status_code=409, content=_error_body("IDEMPOTENT_REPLAY", f"同 idempotency_key 已创建账号 {prior}", reason="replay",
                                                                     extra={"account_id": prior}) | {"data": account_view(row, _acct_caps(agent, row)) if row else None})
        row = await agent.accounts.create(body, actor=p.actor)
        agent.store.settings_set(IDEM_PREFIX + key, row["id"], actor=p.actor)
        request.state.account_id = row["id"]
        return account_data(agent, row)

    @app.patch(f"{prefix}/accounts/{{account_id}}")
    async def patch_account(request: Request, account_id: str):
        p = authorize_account(_principal, request, account_id, "write")
        return account_data(agent, await agent.accounts.patch(account_id, await request.json(), actor=p.actor))

    @app.post(f"{prefix}/accounts/{{account_id}}/enable")
    async def enable_account(request: Request, account_id: str):
        p = authorize_account(_principal, request, account_id, "write")
        return account_data(agent, await agent.accounts.enable(account_id, actor=p.actor))

    @app.post(f"{prefix}/accounts/{{account_id}}/disable")
    async def disable_account(request: Request, account_id: str):
        p, body = await account_write_body(_principal, request, account_id, _json_or_empty)
        result = await agent.accounts.disable(account_id, graceful=bool(body.get("graceful", True)), actor=p.actor)
        return account_data(agent, result)

    @app.post(f"{prefix}/accounts/{{account_id}}/start")
    async def start_account(request: Request, account_id: str):
        p = authorize_account(_principal, request, account_id, "write")
        return action_response(await agent.accounts.start(account_id, actor=p.actor), allow_already=True)

    @app.post(f"{prefix}/accounts/{{account_id}}/stop")
    async def stop_account(request: Request, account_id: str):
        p, body = await account_write_body(_principal, request, account_id, _json_or_empty)
        res = await agent.accounts.stop(account_id, graceful=bool(body.get("graceful", True)), actor=p.actor)
        return action_response(res, allow_already=True)

    @app.post(f"{prefix}/accounts/{{account_id}}/restart")
    async def restart_account(request: Request, account_id: str):
        p = authorize_account(_principal, request, account_id, "write")
        backend = getattr(agent, "stream_backend", None)
        drop = getattr(backend, "drop_account", None)
        if drop is not None:
            try:
                await drop(account_id)
            except Exception as e:
                api.log.warning("重启前拆画面通道失败 account=%s: %r", account_id, e)
        return action_response(await agent.accounts.restart(account_id, actor=p.actor))

    @app.delete(f"{prefix}/accounts/{{account_id}}")
    async def delete_account(request: Request, account_id: str, confirm: Optional[str] = None):
        p = authorize_account(_principal, request, account_id, "admin")
        res = await agent.accounts.delete(account_id, confirm=confirm, actor=p.actor)
        return {"ok": True, **res}

    @app.get(f"{prefix}/accounts/{{account_id}}/state")
    async def account_state(request: Request, account_id: str):
        authorize_account(_principal, request, account_id, "read")
        return {"ok": True, **(await agent.accounts.state_of(account_id))}

    # ------------------------------------------------------------------ 登录阶段(#12/#13/#14/#15/#16b)与 #20/#22/#23
    @app.post(f"{prefix}/accounts/batch")
    async def batch_accounts(request: Request):
        p, body = await read_authorized_json(request, _principal, "write")
        for aid in (body.get("ids") or []) if isinstance(body.get("ids"), list) else []:
            if isinstance(aid, str):
                require_account(p, aid)
        return {"ok": True, **(await agent.accounts.batch(body, actor=p.actor))}

    @app.post(f"{prefix}/accounts/{{account_id}}/login")
    async def login_account(request: Request, account_id: str):
        p, body = await account_write_body(_principal, request, account_id, _json_or_empty)
        return action_response(await agent.accounts.login(account_id, body, actor=p.actor))

    @app.put(f"{prefix}/accounts/{{account_id}}/credential")
    async def put_credential(request: Request, account_id: str):
        p = authorize_account(_principal, request, account_id, "write")
        return account_data(agent, await agent.accounts.set_credential(account_id, await request.json(), actor=p.actor))

    @app.delete(f"{prefix}/accounts/{{account_id}}/credential")
    async def delete_credential(request: Request, account_id: str):
        p = authorize_account(_principal, request, account_id, "write")
        return account_data(agent, await agent.accounts.delete_credential(account_id, actor=p.actor))

    @app.get(f"{prefix}/accounts/{{account_id}}/prompt")
    async def get_prompt(request: Request, account_id: str, login_session_id: Optional[str] = None):
        authorize_account(_principal, request, account_id, "read")
        return {"ok": True, **(await agent.accounts.refresh_prompt(account_id, login_session_id))}

    @app.post(f"{prefix}/accounts/{{account_id}}/login/cancel")
    async def login_cancel(request: Request, account_id: str):
        p, body = await account_write_body(_principal, request, account_id, _json_or_empty)
        return {"ok": True, **(await agent.accounts.login_cancel(account_id, body.get("login_session_id"), actor=p.actor))}

    @app.get(f"{prefix}/accounts/{{account_id}}/capabilities")
    async def account_capabilities(request: Request, account_id: str):
        authorize_account(_principal, request, account_id, "read")
        return {"ok": True, **agent.accounts.capabilities_of(account_id)}

    @app.patch(f"{prefix}/accounts/{{account_id}}/settings")
    async def patch_settings(request: Request, account_id: str):
        p = authorize_account(_principal, request, account_id, "write")
        return account_data(agent, await agent.accounts.patch_settings(account_id, await request.json(), actor=p.actor))

    @app.get(f"{prefix}/resources")
    async def resources(request: Request):
        _principal(request, "read")
        snap = agent.pool.snapshot()
        rows = agent.store.list_accounts()
        by_ch = dict(Counter(row["channel"] for row in rows))
        return {"ok": True, **snap, "accounts": [], "accounts_by_channel": by_ch}
