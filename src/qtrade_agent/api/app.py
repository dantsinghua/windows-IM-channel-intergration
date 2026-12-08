"""FastAPI 应用(02 §2.2.1 / §3.4;00 §10 错误信封;§3.8 版本头)。

本期端点:``/system/version|health``、``/capabilities``、``/accounts``、``/accounts/{id}``、``/accounts/{id}/commands``(#28/#30/#31)、
``/accounts/{id}/send``(#29)、``/sessions``(#26)、``/messages``(#48)、``/messages/{id}``(#49)、``/audit``(#95 简版)、``WS /events``(#3.4.7)。
每次调用记 ``audit_log(kind='api')``;每个响应带 ``X-QT-Api-Version`` / ``X-QT-Agent-Version``;``X-QT-Api-Min`` 不满足回 ``426 UPGRADE_REQUIRED``。
"""
from __future__ import annotations
import glob
import hashlib
import json
import logging
import os
from typing import Any, Optional

from fastapi import FastAPI, Query, Request

from .. import __version__ as AGENT_VERSION
from ..config import WS_PING_INTERVAL_S
from ..models import RESULT_CODES
from ..settings_secrets import VAULT_SCOPE as SETTINGS_VAULT_SCOPE
from .auth import ApiError, Principal, require_account
from .http import _LOOPBACK_ORIGIN_RE, accepted_job, console_cors_origins, make_authorizers, require_found
from .http import _error_body, _json_or_empty, _next_cursor, _page_window, _parse_time, _ws_reject
from ..wechat_uplink import WechatUplinkConflict, confirmed_wechat_uplink, wechat_uplink
from .serialize import (
    account_view, command_view, encode_cursor, mail_cleanup_log_row_view, mail_inbox_row_view,
    mail_outbox_row_view, message_view, session_view, stored_result_view, workflow_run_view,
)
from .routes_ext import register_ext
from .routes_ext2 import job_is_irreversible, register_ext2

log = logging.getLogger("qtrade.api")

CAPS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "capabilities")
API_PREFIX = "/api/v1"

# 00 §10:HTTP 状态映射;不在表里的业务结果码走 200 + CommandResult(#28「同步:200 CommandResult」)
HTTP_BY_CODE = {"INVALID_ARGS": 400, "UNAUTHORIZED": 401, "FORBIDDEN": 403, "TARGET_NOT_FOUND": 404, "RESOURCE_EXHAUSTED": 409,
                "IDEMPOTENT_REPLAY": 409, "CONFIRM_EXPIRED": 409, "RATE_LIMITED": 429, "DISK_FULL": 507, "NOT_READY": 503, "INTERNAL": 500,
                "UPGRADE_REQUIRED": 426}


def load_capabilities() -> tuple[list[dict[str, Any]], str]:
    items = []
    h = hashlib.sha256()
    for p in sorted(glob.glob(os.path.join(CAPS_DIR, "*.json"))):
        with open(p, "rb") as f:
            raw = f.read()
        h.update(raw)
        cap = json.loads(raw)
        cap["high_risk"] = cap["danger"]        # 只读别名,兼容一轮(02 #21)
        items.append(cap)
    return items, f"{h.hexdigest()[:8]}-{AGENT_VERSION}"


#: `settings` 里存「用户填的对外域名」的唯一键(02 #102 逐字 `settings api.public_domain`;07 §2:不在 agent.toml 里)。
#: #88/#89 的 `api` 组与 #102 的 `configured_domain` **必须用同一把键**,否则写得进读不回。
API_PUBLIC_DOMAIN_KEY = "api.public_domain"


def create_api(agent) -> FastAPI:
    """``agent`` = app.AgentApp(持 store/bus/events/health/scheduler/cfg/clock/adapters)。"""
    cfg = agent.cfg
    app = FastAPI(title="QTrade Agent", version=AGENT_VERSION, docs_url=None, redoc_url=None, openapi_url=None)
    caps, caps_version = load_capabilities()
    caps_by_op = {c["op"]: c for c in caps}
    app.state.capabilities_version = caps_version
    # #52 的 `expires_at` 来源:`jobs.expires_ms` 由 `Store.job_create` 按本值填(R4-13「jobs 随产物」;
    # 键 = `[retention] export_jobs_days`,docs/07 已登记,缺省 7)。此前该列全程没有写点 ⇒ `expires_at` 恒 null。
    agent.store.job_retention_days = int(getattr(cfg.retention, "export_jobs_days", 7))

    from .routes import (
        account_lifecycle, account_tools, audit, commands, events, jobs, mail_connection,
        mail_templates, messages, probe_target, settings, system_health,
        workflows,
    )
    audit.register_http(app, API_PREFIX, agent, cfg, caps_version)
    _principal, _principal_async = make_authorizers(agent)
    system_health.register(app, API_PREFIX, agent, cfg, caps, caps_version, _principal)
    @app.get(f"{API_PREFIX}/accounts")
    def list_accounts(request: Request, channel: Optional[str] = None, state: Optional[str] = None, enabled: Optional[bool] = None,
                            include_stopped: bool = True, include_deleted: bool = False,
                            since: Optional[str] = None, until: Optional[str] = None,
                            limit: int = Query(100, ge=1, le=500), cursor: Optional[str] = None):
        """#1,级别 R。**C-42 统一分页**:``?since&until&limit&cursor`` → ``{ok, data, next_cursor}``
        (排序 = ``created_ms`` 降序,游标 G-16;`limit` 真生效,不静默忽略)。"""
        p = _principal(request, "read")
        before, since_ms, until_ms = _page_window(cursor, since, until)
        rows = agent.store.read_snapshot(agent.store.list_accounts_page, channel=channel, state=state, enabled=enabled, include_deleted=include_deleted,
                                              since_ms=since_ms, until_ms=until_ms, limit=limit, before=before)
        nxt = _next_cursor(rows, limit, ts_key="created_ms")
        rows = [r for r in rows if p.allows_account(r["id"]) and (include_stopped or r["state"] != "stopped")]
        return {"ok": True, "data": [account_view(r, account_lifecycle._acct_caps(agent, r)) for r in rows], "next_cursor": nxt}
    account_lifecycle.register(app, API_PREFIX, agent, _principal)
    commands.register(app, API_PREFIX, agent, cfg, caps_by_op, _principal, _principal_async)
    register_message_queries(app, _principal, agent)
    audit.register(app, API_PREFIX, agent, _principal)
    account_lifecycle.register_switch(app, API_PREFIX, agent, _principal)
    workflows.register(app, API_PREFIX, agent, _principal)
    system_health.register_metrics(app, API_PREFIX, agent, _principal)
    jobs.register(app, API_PREFIX, agent, _principal)
    probe_target.register_results(app, API_PREFIX, agent, _principal)
    events.register_webhooks(app, API_PREFIX, agent, cfg, _principal)
    messages.register_media(app, API_PREFIX, agent, _principal)
    account_tools.register(app, API_PREFIX, agent, cfg, _principal)
    put_settings_mail = settings.register_mail(app, API_PREFIX, agent, cfg, _principal)
    # ---- 02 §3.4 里此前没有执行体的那批端点(#24/#36/#51/#74/#75/#78/#80/#84/#85/#86/#87/#90~#93)。
    #      🔴 注册点**必须在 `/settings/{group}` 兜底路由之前**:`/settings/api-clients` 与 `{group}` 都是
    #      FULL 匹配,FastAPI 按注册顺序取先到的,晚注册就会被 `{group}` 当成「未知配置组」吃掉。
    register_ext(app, agent=agent, cfg=cfg, prefix=API_PREFIX, principal=_principal,
                 json_or_empty=_json_or_empty, caps_by_op=caps_by_op)
    # ---- 第二批(#8/#16/#27/#33/#34/#35/#37/#50/#52/#53/#54/#82/#83);同样必须排在 `/settings/{group}` 之前。
    register_ext2(app, agent=agent, cfg=cfg, prefix=API_PREFIX, principal=_principal,
                  json_or_empty=_json_or_empty, caps_by_op=caps_by_op)
    # ---- #88/#89 的 `{group}` 兜底路由必须**排在全部具体 `/settings/*` 路由之后**(FastAPI 按注册顺序匹配,
    #      否则 `/settings/webhooks` 会先被 `{group}` 吃掉)
    from ..ossbox.routes import register_ossbox_settings
    register_ossbox_settings(app, agent=agent, prefix=API_PREFIX, principal=_principal)
    settings.register(app, API_PREFIX, agent, cfg, _principal, put_settings_mail)
    mail_connection.register(app, API_PREFIX, agent, _principal)
    mail_templates.register(app, API_PREFIX, agent, _principal)
    register_mail_folders(app, API_PREFIX, agent, _principal)
    mail_connection.register_hmac(app, API_PREFIX, agent, _principal)
    mail_templates.register_preview(app, API_PREFIX, agent, cfg, _principal)
    events.register(app, API_PREFIX, agent)
    # ------------------------------------------------------------------ R6-85:桌面壳跨源直连的 CORS(最外层,预检不进审计/鉴权)
    # 2026-10-10 真实链路实测:渲染进程按 `qt.endpoint.agent` 绝对地址直连 Agent,页面来源是 Vite 回环源或 `file://`(Origin: null),
    # 带 `X-Trace-Id`/`X-QT-Api-Min` 自定义头 ⇒ 浏览器先发 OPTIONS 预检,此前 Agent 回 405,桌面壳一条 API 都发不出去。
    # 🔴 放行表 = `[api] console_origins`,只收 `null` 与回环 http(s) 源;它只决定「浏览器要不要把响应交给页面」,不是鉴权。
    from .body_limit import RequestBodyLimitMiddleware
    app.add_middleware(RequestBodyLimitMiddleware)
    from starlette.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=console_cors_origins(cfg.api.console_origins),
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Accept", "Authorization", "Content-Type", "X-Trace-Id", "X-QT-Api-Min", "X-Idempotency-Key"],
        expose_headers=["X-QT-Api-Version", "X-QT-Agent-Version", "X-QT-Capabilities-Version", "X-QT-Trace-Id",
                        "X-QT-Media-Id", "X-QT-Sha256", "Retry-After", "Date", "Content-Disposition"],
        max_age=600,
    )
    return app


def register_list_workflow_runs(app, _principal, agent, _wf_or_404):
    @app.get(f"{API_PREFIX}/workflows/{{workflow_id}}/runs")
    async def list_workflow_runs(request: Request, workflow_id: str, since: Optional[str] = None,
                                 until: Optional[str] = None, limit: int = Query(50, ge=1, le=500),
                                 cursor: Optional[str] = None):
        """#44:分页(02 #44「分页」= C-42 ``since/until/limit/cursor`` → ``{data, next_cursor}``;此前收 ``limit`` 却不回
        ``next_cursor`` ⇒ 静默截断)。排序 ``(started_ms, run_id)`` 降序;游标**先按库行算、再转视图**。"""
        _principal(request, "read")
        _wf_or_404(workflow_id)
        before, since_ms, until_ms = _page_window(cursor, since, until)
        rows = agent.workflows.runs(workflow_id, limit=limit, since_ms=since_ms, until_ms=until_ms, before=before)
        nxt = _next_cursor(rows, limit, ts_key="started_ms", id_key="run_id")
        return {"ok": True, "data": [workflow_run_view(r) for r in rows], "next_cursor": nxt}


def register_mail_folders(app, prefix, agent, _principal):
    from .routes.mail_connection import _mail_or_503, _mail_route_scopes

    def page_source(request, since, until, limit, cursor):
        _principal(request, "read")
        before, since_ms, until_ms = _page_window(cursor, since, until)
        return _mail_or_503(agent).ms, dict(before=before, since_ms=since_ms, until_ms=until_ms, limit=limit)

    def scoped_page(rows, limit, ts_key, row_view):
        nxt = _next_cursor(rows, limit, ts_key=ts_key)
        scopes = _mail_route_scopes(agent)
        return {"ok": True, "data": [row_view(r, route=scopes.get(r.get("route_id"))) for r in rows], "next_cursor": nxt}

    @app.get(f"{API_PREFIX}/mail/inbox")
    async def mail_inbox(request: Request, status: Optional[str] = None, since: Optional[str] = None, until: Optional[str] = None,
                         q: Optional[str] = None, limit: int = Query(100, ge=1, le=500), cursor: Optional[str] = None):
        """#58,级别 R。**C-42 统一分页**:排序 = ``received_ms`` 降序,游标 G-16。

        🔴 出参走 ``mail_inbox_row_view``(**不是库行原样**):时间列 ISO 8601(00 §6「时间(API/事件/**邮件**)」)、
        列表**不含** ``body_text``(#58 逐字「详情才给」)。``next_cursor`` 仍按**库行**的 ``received_ms`` 算
        (视图里已经没有 ``*_ms`` 了,先算游标再转视图,C-42 翻页行为不变)。
        """
        store, page = page_source(request, since, until, limit, cursor)
        return scoped_page(store.inbox_list_page(status=status, q=q, **page), limit, "received_ms", mail_inbox_row_view)

    @app.get(f"{prefix}/mail/inbox/{{inbox_id}}")
    async def mail_inbox_get(request: Request, inbox_id: int):
        """#59,级别 R:含解析字段与 ``reason``;**正文只在本端点给**(#58 逐字「详情才给」)。

        与 #58 同一个视图(时间 ISO、``id`` 字符串),只是多带 ``body_text``。
        """
        _principal(request, "read")
        row = require_found(_mail_or_503(agent).ms.inbox_get(inbox_id), "邮件不存在:", inbox_id)
        scopes = _mail_route_scopes(agent)
        return {"ok": True, "data": mail_inbox_row_view(row, route=scopes.get(row.get("route_id")), with_body=True)}

    @app.post(f"{prefix}/mail/inbox/{{inbox_id}}/reparse")
    async def mail_reparse(request: Request, inbox_id: int):
        """#60,级别 W:对 ``PARSE_FAILED/SIG_INVALID/UNSUPPORTED`` 重新解析(模板修正后)。"""
        _principal(request, "write")
        mail = _mail_or_503(agent)
        row = require_found(mail.ms.inbox_get(inbox_id), "邮件不存在:", inbox_id)
        if row["status"] not in ("PARSE_FAILED", "SIG_INVALID", "UNSUPPORTED"):
            raise ApiError(409, "NOT_APPLICABLE", f"当前状态 {row['status']} 不可重新解析", reason="bad_status")
        return {"ok": True, "status": await agent.run_blocking(mail.reparse, inbox_id)}

    @app.get(f"{API_PREFIX}/mail/outbox")
    async def mail_outbox(request: Request, status: Optional[str] = None, kind: Optional[str] = None,
                          since: Optional[str] = None, until: Optional[str] = None,
                          limit: int = Query(100, ge=1, le=500), cursor: Optional[str] = None):
        """#61,级别 R。**C-42 统一分页**:排序 = ``created_ms`` 降序,游标 G-16。

        🔴 出参走 ``mail_outbox_row_view``(01 §2.7.8 发件队列列 + ISO 时间),库行的正文与投递内部列不下发;
        ``next_cursor`` 同 #58,先按库行 ``created_ms`` 算好再转视图。
        """
        store, page = page_source(request, since, until, limit, cursor)
        return scoped_page(store.outbox_list_page(status=status, kind=kind, **page), limit, "created_ms", mail_outbox_row_view)

    def writable_outbox(request, outbox_id):
        _principal(request, "write")
        mail = _mail_or_503(agent)
        require_found(mail.ms.outbox_get(outbox_id), "出站邮件不存在:", outbox_id)
        return mail

    @app.post(f"{prefix}/mail/outbox/{{outbox_id}}/resend")
    async def mail_resend(request: Request, outbox_id: int):
        """#62,级别 W:``DEAD`` 重投(新行,``dedup_key`` 加后缀)。"""
        mail = writable_outbox(request, outbox_id)
        return {"ok": True, "outbox_id": mail.sender.resend(outbox_id) if mail.sender else None}

    @app.post(f"{prefix}/mail/outbox/{{outbox_id}}/discard")
    async def mail_discard(request: Request, outbox_id: int):
        """#63,级别 W:置 ``DISCARDED``。"""
        mail = writable_outbox(request, outbox_id)
        mail.sender.discard(outbox_id)
        return {"ok": True, "discarded": True}

    @app.post(f"{prefix}/mail/cleanup/run")
    async def mail_cleanup_run(request: Request):
        """#64,级别 A → ``202 {job_id}``(``jobs.kind='mail_cleanup'``);§2.6.6 只置标志,真清在下一轮取信同连接里。"""
        p = _principal(request, "admin")
        mail = _mail_or_503(agent)
        body = await _json_or_empty(request)
        job_id = agent.store.job_create(kind="mail_cleanup", actor=p.actor,
                                        params={"dry_run": bool(body.get("dry_run", False)), "trigger": "manual"})
        for cleaner in mail.cleaners.values():
            cleaner.manual_requested = True
        agent.store.job_finish(job_id, ok=True, result={"requested_mailboxes": sorted(mail.cleaners)})
        return accepted_job(job_id)

    @app.get(f"{API_PREFIX}/mail/cleanup/log")
    async def mail_cleanup_log(request: Request, since: Optional[str] = None, until: Optional[str] = None,
                               limit: int = Query(50, ge=1, le=500), cursor: Optional[str] = None):
        """#65,级别 R。**C-42 统一分页**(02 #65 逐字「分页」):排序 = ``started_ms`` 降序,游标 G-16。

        🔴 出参走 ``mail_cleanup_log_row_view``(此前 ``SELECT *`` 原样透出 `started_ms`/`finished_ms`/`detail_json`),
        且此前收 `limit` 却不回 `next_cursor` —— 超出 `limit` 的轮次被静默丢掉(与 hmac-keys P-5 同型)。
        ``next_cursor`` 先按**库行**的 ``started_ms`` 算,再转视图(视图里已没有 ``*_ms``)。
        """
        store, page = page_source(request, since, until, limit, cursor)
        rows = store.cleanup_log_list_page(**page)
        nxt = _next_cursor(rows, limit, ts_key="started_ms")
        return {"ok": True, "data": [mail_cleanup_log_row_view(r) for r in rows], "next_cursor": nxt}


def register_message_queries(app, _principal, agent):
    from .routes.messages import visible_message

    @app.get(f"{API_PREFIX}/sessions")
    def list_sessions(request: Request, account_id: Optional[str] = None, keyword: Optional[str] = None, kind: Optional[str] = None,
                            since: Optional[str] = None, until: Optional[str] = None,
                            limit: int = Query(100, ge=1, le=500), cursor: Optional[str] = None):
        """#26,级别 R。**C-42 统一分页**:排序 = ``last_msg_ms`` 降序(空值按 0),游标 G-16。"""
        p = _principal(request, "read")
        before, since_ms, until_ms = _page_window(cursor, since, until)
        rows = agent.store.read_snapshot(agent.store.list_sessions_page, account_id=account_id, keyword=keyword, kind=kind,
                                              since_ms=since_ms, until_ms=until_ms, limit=limit, before=before,
                                              allowed_accounts=None if "*" in p.allow_accounts else p.allow_accounts)
        nxt = _next_cursor(rows, limit, ts_key="last_msg_ms")
        return {"ok": True, "data": [session_view(r) for r in rows if p.allows_account(r["account_id"])], "next_cursor": nxt}

    @app.get(f"{API_PREFIX}/stats/messages")
    def message_stats(request: Request):
        p = _principal(request, "read")
        counts = agent.store.read_snapshot(agent.store.message_stats,
                                           allowed_accounts=None if "*" in p.allow_accounts else p.allow_accounts)
        return {"ok": True, "data": counts}

    @app.get(f"{API_PREFIX}/messages")
    def list_messages(request: Request, account_id: Optional[str] = None, session_id: Optional[str] = None, dir: Optional[str] = None,
                            type: Optional[str] = None, state: Optional[str] = None, since: Optional[str] = None, until: Optional[str] = None,
                            sender: Optional[str] = None, q: Optional[str] = None, limit: int = Query(100, ge=1, le=500), cursor: Optional[str] = None):
        p = _principal(request, "read")
        if account_id:
            require_account(p, account_id)
        before, since_ms, until_ms = _page_window(cursor, since, until)
        rows, slow = agent.store.read_snapshot(agent.store.query_messages, account_id=account_id, session_id=session_id, dir=dir, type=type, state=state, since_ms=since_ms,
                                                until_ms=until_ms, sender=sender, q=q, limit=limit, before=before,
                                                allowed_accounts=None if "*" in p.allow_accounts else p.allow_accounts)
        rows = [r for r in rows if p.allows_account(r["account_id"])]
        out: dict[str, Any] = {"ok": True, "data": [message_view(r) for r in rows],          # §3.4 通用 C-42:{ok, data, next_cursor}(R6-53)
                               "next_cursor": encode_cursor(rows[-1]["ts_ms"], rows[-1]["id"]) if len(rows) == limit else None}
        if slow:
            out["slow_match"] = True
        return out

    # ------------------------------------------------------------------ sessions / messages
    @app.get(f"{API_PREFIX}/messages/{{message_id}}")
    def get_message(request: Request, message_id: str):
        p = _principal(request, "read")
        row = agent.store.read_snapshot(visible_message, agent, p, message_id)
        return {"ok": True, "data": message_view(row)}


def register_list_commands(app, _principal, agent):
    @app.get(f"{API_PREFIX}/accounts/{{account_id}}/commands")
    async def list_commands(request: Request, account_id: str, status: Optional[str] = None, op: Optional[str] = None, limit: int = Query(100, ge=1, le=500)):
        p = _principal(request, "read")
        require_account(p, account_id)
        rows = agent.store.list_commands(account_id, status=status, op=op, limit=limit)
        return {"ok": True, "data": [{"command": command_view(r), "result": stored_result_view(r)} for r in rows]}


def register_list_audit(app, _principal, query):
    @app.get(f"{API_PREFIX}/audit")
    async def list_audit(request: Request, kind: Optional[str] = None, actor: Optional[str] = None,
                         account_id: Optional[str] = None, action: Optional[str] = None,
                         since: Optional[str] = None, until: Optional[str] = None,
                         limit: int = Query(100, ge=1, le=1000), cursor: Optional[str] = None,
                         fmt: Optional[str] = None):
        """#95,级别 R(**A 可看全部 actor**,非 A 只看自己)。``?fmt=csv`` 导出;分页用 ``cursor``(G-16 同款)。"""
        p = _principal(request, "read")
        return query(p, kind, actor, account_id, action, since, until, limit, cursor, fmt)
