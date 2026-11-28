from __future__ import annotations
import asyncio
import json
import re
from typing import Any, Optional

from .audit import record_api_audit
from .. import app as api
from ...events import iso8601
from ...ids import ulid
from ..auth import Principal
from ..http import (
    ApiError, JSONResponse, Request, _error_body, _json_or_empty, invalid_field,
    read_authorized_json, reject_invalid,
)

# ------------------------------------------------------------------ 邮件 /mail(06 §3.2;命名以 06 为准,C-29)
#: `[mail.inbound.hmac]` 的发件人短名表在 `settings` 里的键前缀(`mail.hmac.<短名>`);#67/#68/GET 三处同源。
MAIL_HMAC_PREFIX = "mail.hmac."


def _mail_or_503(agent):
    if getattr(agent, "mail", None) is None:
        raise ApiError(503, "NOT_READY", "邮件服务未装配", reason="mail_not_wired", retryable=True)
    return agent.mail


def optional_mail_routes(agent):
    try:
        return _mail_or_503(agent).ms.routes_list()
    except ApiError:
        return []


def _mail_route_scopes(agent) -> dict[Any, str]:
    """``route_id → scope``(取值 = 01 §4 ``qt-mail-health-route-{scope}`` 的那一套:
        ``default`` / ``qidian|qq|wechat`` / ``<account_id>``);给 #58/#59/#61 行的 ``route`` 列用。

        邮件服务没装配时回空表(``route`` 全为 ``null``),不因此让列表整个 503。
        """
    return {r["id"]: r["account_id"] or r["channel"] or "default" for r in optional_mail_routes(agent)}


def _hmac_route_id(short: str, routes: list[dict[str, Any]]) -> Optional[str]:
    """短名落在哪条路由的 ``inbound_json.hmac{短名: secret_ref}`` 里(06 §3.1 表);全局短名回 ``None``。

        短名本身**全局唯一、不带 route 维度**(R6-23),这一列只是让 P-SET 知道它挂在哪块卡片上。
        """
    for r in routes:
        try:
            inbound = json.loads(r.get("inbound_json") or "{}")
        except ValueError:
            continue
        if short in (inbound.get("hmac") or {}):
            return r.get("id")
    return None


def _transport_of(p: Principal) -> str:
    """🔴 承重墙(基线 §11.17 ③):``transport`` **只能取自鉴权上下文**,绝不许调用方在 body 里指定。

        控制台会话 = ``console``、loopback = ``local``、邮件入口 = ``email``(邮件入口永远走不到本端点)。
        写审计时 ``console → 'http'``(``audit_log.transport`` 的 CHECK 只收 local/http/email/system,见 rulings R6-58 (n))。"""
    return "local" if p.transport == "local" else "console"


def _mail_status_single(mail: Any, row: dict[str, Any]) -> dict[str, Any]:
    """02 #56 单条形状;``enabled`` = 全局 ``[mail] enabled`` 且该路由 ``enabled``(停用路由带 id 也查得到)。"""
    r = next((x for x in mail.routes.routes if str(x.id) == row["route_id"]), None)
    return {"enabled": bool(mail.cfg.enabled and (r is None or r.enabled)),
            **{k: row[k] for k in ("route", "inbound", "outbound", "cleanup")}}


def register(app, prefix, agent, _principal):
    @app.get(f"{prefix}/mail/status")
    async def mail_status(request: Request, route: Optional[str] = None, route_id: Optional[str] = None):
        """#56,级别 R。形状照 02 #56 逐字:不带 ``route_id`` ⇒ ``{enabled, routes:[{route_id, channel, account_id, route,
        inbound, outbound, cleanup}]}``(全部启用路由);带 ⇒ 单条 ``{enabled, route, inbound, outbound, cleanup}``,
        没有这条路由 ⇒ ``404``(此前回 ``data:[]``;02 #56 未写,按全册 `TARGET_NOT_FOUND` 惯例)。
        🔴 信封**顶层平铺 + ``ok``**、不包 ``data``:02 §3.4 通用 R6-55「响应列直接给出字面键集的端点顶层平铺」,
        #56 的响应列正是字面键集(不是 §7 对象名、也不是 C-42 列表)。``?route=`` 是 06 §2.7 的旧参数名,照收。"""
        _principal(request, "read")
        mail = _mail_or_503(agent)
        rid = route_id or route
        rows = mail.status(rid)
        if rid is None:
            return {"ok": True, "enabled": bool(mail.cfg.enabled), "routes": rows}
        if not rows:
            raise ApiError(404, "TARGET_NOT_FOUND", f"路由不存在:{rid}")
        return {"ok": True, **_mail_status_single(mail, rows[0])}

    @app.post(f"{prefix}/mail/fetch")
    async def mail_fetch(request: Request):
        """#57,级别 W:``{route_id?}`` 手动触发一轮收 → ``202 {run_id}``(发件队列由投递器自动排空,单封用 #62)。"""
        p = _principal(request, "write")
        mail = _mail_or_503(agent)
        body = await _json_or_empty(request)
        route_id = body.get("route_id")
        keys = [r.mailbox_key for r in mail.routes.routes if route_id is None or str(r.id) == str(route_id)]
        if route_id is not None and not keys:
            raise ApiError(404, "TARGET_NOT_FOUND", f"路由不存在:{route_id}")
        run_id = ulid(agent.clock())

        async def one_round() -> None:
            out = await asyncio.to_thread(lambda: {k: f.run_once() for k, f in mail.fetchers.items() if k in keys})
            await mail.dispatch(agent.bus)
            api.log.info("#57 手动取信 run=%s:%s", run_id, out)

        asyncio.create_task(one_round(), name=f"mail-fetch:{run_id}")
        record_api_audit(agent, p, "mail.fetch", {"run_id": run_id, "route_id": route_id})
        return JSONResponse(status_code=202, content={"ok": True, "run_id": run_id, "mailboxes": sorted(keys)})

    @app.post(f"{prefix}/mail/test")
    async def mail_test(request: Request):
        """#66,级别 A:``{which:'inbound'|'outbound', route_id?}`` 连通 + 登录测试;
        ``inbound`` 同时报 ``imap_ok``/``pop3_ok`` 两个结论(E-1 回落的前置判断)。

        **只连配置里那一个邮件账号**,不发任何邮件;开发容器里后端是 ``FakeImap``/``FakePop3``/``FakeSmtp``。"""
        _principal(request, "admin")
        mail = _mail_or_503(agent)
        body = await _json_or_empty(request)
        which = body.get("which")
        reject_invalid(which not in ("inbound", "outbound"), "/which", "bad_which", "which 须为 inbound|outbound")
        route_id = body.get("route_id")
        route = next((r for r in mail.routes.routes if route_id is None or str(r.id) == str(route_id)), None)
        if route is None:
            raise ApiError(404, "TARGET_NOT_FOUND", f"路由不存在:{route_id}")

        def probe(factory, label: str) -> dict[str, Any]:
            if factory is None:
                return {f"{label}_ok": False, f"{label}_error": "backend_not_wired"}
            try:
                backend = factory(route)
                backend.connect()
                backend.login()
                closer = getattr(backend, "logout", None) or getattr(backend, "close", None)
                if closer is not None:
                    closer()
            except Exception as e:
                return {f"{label}_ok": False, f"{label}_error": repr(e)[:200]}
            return {f"{label}_ok": True}

        if which == "outbound":
            out = await asyncio.to_thread(probe, mail.smtp_factory, "smtp")
        else:
            imap = await asyncio.to_thread(probe, mail.imap_factory, "imap")
            pop3 = await asyncio.to_thread(probe, mail.pop3_factory, "pop3")
            out = {**imap, **pop3}
        return {"ok": True, "which": which, "route_id": route.id, **out}


def register_hmac(app, prefix, agent, _principal):
    @app.get(f"{prefix}/mail/hmac-keys")
    async def mail_hmac_keys_list(request: Request):
        """**HMAC 发件人短名表(只读)**,级别 A。**全量返回,不分页**。

        🔴 **本端点是短名表的唯一来源**:02 #88 的 `mail` 组逐字写着「`senders[].shortname` **不随本组下发**
        (它属 `[mail.inbound.hmac]`,从 `GET /mail/hmac-keys` 侧取)——两处都下发会让前端拿到两份可能不一致的短名表」
        (R6-58 (ac))。而 02 §3.4 端点表此前只有 #67 `POST` / #68 `DELETE`,**这个 `GET` 没有编号** ⇒ 实现里
        它就成了 `405`,P-SET 的短名表因此恒空。本端点按 (ac) 那句 + 06 §2.3.4/§3.2 的字段补上,**待文档方补登编号**。

        🔴 **绝不回密钥值**:只回 `secret_ref`(`vault://mail/hmac/cmd/<短名>`),明文只在 #67 那一次下发。

        🔴 **不分页(不接受 `limit`,也不回 `next_cursor`)**,理由三条(独立联调 P-5,待文档方随编号一并登记):
        ① C-42「分页/时间参数全端点统一」是对 **§3.4 端点表里的端点**说的,而本端点**至今没有编号**、不在那张表里;
        ② C-42 的游标 G-16 = ``base64url(JSON{"ts_ms", "id"})``,要一个**时间排序列 + 行主键**;短名表存在
           ``settings`` 的 ``mail.hmac.<短名>`` 键值对里,既没有稳定的排序时间列也没有行主键,游标无从构造;
        ③ 短名表 = ``[mail.inbound.hmac]`` 的发件人白名单,一个发件人一把钥(#67),规模天然很小。
        此前「收 `limit` 却不回 `next_cursor`」是最坏的一种:**超出 `limit` 的短名被静默丢掉**,P-SET 的白名单看着
        是全的、实际少几行,而少一行就等于那位发件人的指令邮件全被 ``SENDER_DENIED``。
        """
        _principal(request, "admin")
        # 邮件服务没装配也要能列短名表(短名存在 `settings`,不依赖 mail 服务)
        routes = optional_mail_routes(agent)
        rows = agent.store.settings_list_prefix(MAIL_HMAC_PREFIX)
        out = []
        for r in rows:
            short = r["key"][len(MAIL_HMAC_PREFIX):]
            val = r["value"] if isinstance(r["value"], dict) else {}
            out.append({
                "short_name": short,
                "sender": val.get("sender"),
                "route_id": _hmac_route_id(short, routes),
                "enabled": True,                      # 吊销(#68)= 删条目 ⇒ 列出来的就是启用中的
                "secret_ref": val.get("secret_ref"),
                "created_at": iso8601(int(val["created_ms"])) if val.get("created_ms") else iso8601(r["updated_ms"]),
            })
        return {"ok": True, "data": out}

    @app.post(f"{prefix}/mail/hmac-keys")
    async def mail_hmac_key_put(request: Request):
        """#67,级别 A:``{sender, short_name}`` → 写 Vault ``vault://mail/hmac/cmd/<短名>``(R6-10;确认钥无此端点)。"""
        p, body = await read_authorized_json(request, _principal, "admin")
        short = str(body.get("short_name") or "")
        reject_invalid(not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", short),
                       "/short_name", "short_name_invalid", "short_name 须匹配 ^[A-Za-z0-9._-]{1,32}$")
        reject_invalid(not body.get("sender"), "/sender", "bad_sender", "sender 必填")
        ref = f"mail/hmac/cmd/{short}"
        if agent.store.settings_get(f"{MAIL_HMAC_PREFIX}{short}"):
            raise invalid_field("/short_name", "short_name_taken", f"短名 {short} 已被占用")
        secret = ulid() + ulid()
        now = agent.clock()
        await agent.vault.put(ref, secret, scope="mail")
        agent.store.settings_set(f"{MAIL_HMAC_PREFIX}{short}",
                                 {"sender": str(body["sender"]), "secret_ref": f"vault://{ref}", "created_ms": now},
                                 actor=p.actor, now_ms=now)
        return {"ok": True, "short_name": short, "secret_ref": f"vault://{ref}", "secret": secret}   # secret 一次性下发,不再回读

    @app.delete(f"{prefix}/mail/hmac-keys/{{short_name}}")
    async def mail_hmac_key_delete(request: Request, short_name: str):
        """#68,级别 A:按**短名**定位吊销(不按 sender);不存在 → 404。"""
        p = _principal(request, "admin")
        if not agent.store.settings_get(f"{MAIL_HMAC_PREFIX}{short_name}"):
            raise ApiError(404, "TARGET_NOT_FOUND", f"短名不存在:{short_name}")
        await agent.vault.delete(f"mail/hmac/cmd/{short_name}")
        agent.store.settings_set(f"{MAIL_HMAC_PREFIX}{short_name}", None, actor=p.actor)
        return {"ok": True, "revoked": True, "short_name": short_name}

    @app.get(f"{prefix}/mail/pending-confirms")
    async def mail_pending_confirms(request: Request):
        """#68b,级别 A:出参**恰八键**(R6-7 定死)。视图在 ``MailStore.pending_confirms``(时间 ISO、``id`` 字符串),
        与 ``confirms.list()`` 同一份,这里不再二次加工。"""
        _principal(request, "admin")
        return {"ok": True, "data": _mail_or_503(agent).confirms.list() if _mail_or_503(agent).confirms else []}

    def _confirm_reply(outcome) -> JSONResponse:
        if outcome.ok:
            return JSONResponse(status_code=outcome.http_status, content={"ok": True, "code": outcome.code, "id": outcome.inbox_id})
        return JSONResponse(status_code=outcome.http_status,
                            content=_error_body(outcome.code, outcome.reason or outcome.code, reason=outcome.reason,
                                                needs_human=True, extra={"id": outcome.inbox_id}))

    def confirmation_queue(request):
        p = _principal(request, "admin")
        mail = _mail_or_503(agent)
        if mail.confirms is None:
            raise ApiError(503, "NOT_READY", "邮件确认队列未装配", reason="mail_not_wired", retryable=True)
        return p, mail.confirms

    @app.post(f"{prefix}/mail/pending-confirms/{{inbox_id}}/approve")
    async def mail_confirm_approve(request: Request, inbox_id: int):
        """#68c,级别 A:按 ``{id}`` 操作、**不核验任何 nonce**(v1 `danger_confirm_via` 恒 `console`)。"""
        p, confirms = confirmation_queue(request)
        return _confirm_reply(confirms.approve(inbox_id, actor=p.actor, transport=_transport_of(p)))

    @app.post(f"{prefix}/mail/pending-confirms/{{inbox_id}}/reject")
    async def mail_confirm_reject(request: Request, inbox_id: int):
        """#68d,级别 A。"""
        p, confirms = confirmation_queue(request)
        return _confirm_reply(confirms.reject(inbox_id, actor=p.actor, transport=_transport_of(p)))
