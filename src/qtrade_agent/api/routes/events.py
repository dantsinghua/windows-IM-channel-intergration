from __future__ import annotations
import asyncio
import json
import time
from typing import Any, Optional

from ...config import WS_PING_INTERVAL_S
from ...events import iso8601
from ...ids import ulid
from ..auth import Principal, principal_from_row, require_client_ip
from ..http import (
    ApiError, Request, WebSocket, WebSocketDisconnect, _ws_reject, invalid_field,
    read_authorized_json, reject_invalid, require_found, websocket_bearer,
)
from .audit import record_api_audit, settings_audit


def register(app, prefix, agent):
    # ------------------------------------------------------------------ WS /events(02 §3.4.7)
    @app.websocket(f"{prefix}/events")
    async def ws_events(ws: WebSocket):
        """§3.4.7 握手:``Authorization`` 头或 ``?token=``(浏览器 WS 不能带头);
        **HMAC 客户端用 ``?app_id&ts&nonce&sig``**(对 ``GET /api/v1/events`` 签)。"""
        transport = "local" if (ws.client and ws.client.host in ("127.0.0.1", "::1")) else "http"
        q = ws.query_params
        p: Optional[Principal] = None
        if q.get("app_id") and q.get("sig") and getattr(agent, "hmac", None) is not None:
            # canonical 的 query 里**不含签名四件套本身**(否则自指);与 HTTP 侧同一套 canonical_string
            rest = "&".join(f"{k}={v}" for k, v in sorted(q.items()) if k not in ("app_id", "ts", "nonce", "sig"))
            try:
                res = await agent.hmac.verify(method="GET", path=f"{prefix}/events", query=rest, body=b"",
                                              headers={"X-QT-AppId": q["app_id"], "X-QT-Timestamp": q.get("ts", ""),
                                                       "X-QT-Nonce": q.get("nonce", ""), "X-QT-Signature": q["sig"]},
                                              client_ip=ws.client.host if ws.client else None)
                p = res.principal
            except ApiError:
                return await _ws_reject(ws, 4401, "HMAC 签名校验未过")
        if p is None:
            token = websocket_bearer(ws) or q.get("token", "")
            row = await agent.run_blocking(agent.store.read_snapshot, agent.store.api_client_by_token, token) if token else None
            if row is None:
                return await _ws_reject(ws, 4401, "缺少或无效的令牌")
            try:
                require_client_ip(row, ws.client.host if ws.client else None)
            except ApiError:
                return await _ws_reject(ws, 4401, "Source IP is not permitted")
            p = principal_from_row(row, transport=transport)
        await ws.accept()
        try:
            first = await asyncio.wait_for(ws.receive_json(), timeout=10)
        except WebSocketDisconnect:
            return                                   # 客户端已断(刷新/关标签页):连接已关,再 close 会抛 RuntimeError(e2e-rootfs-2 D-2)
        except (asyncio.TimeoutError, ValueError):
            await ws.close(code=4400, reason="10 秒内未收到合法的首帧订阅")
            return
        if not isinstance(first, dict) or not isinstance(first.get("subscribe"), dict):   # R6-53:首帧必须是含 subscribe 对象的 JSON
            await ws.close(code=4400, reason="首帧须为 {subscribe:{…}}")
            return
        sub = first["subscribe"]
        events_f = set(sub.get("events") or [])
        accounts_f = set(sub.get("accounts") or ["*"])
        channels_f = set(sub.get("channels") or [])
        since_seq = sub.get("since_seq")
        mn, mx = await agent.run_blocking(agent.store.read_snapshot, agent.store.outbox_seq_bounds)
        subscribed_after = mx or 0
        if since_seq is not None:
            if mn is not None and int(since_seq) + 1 < mn:
                await ws.send_json({"replay": "truncated", "from_seq": mn})
                last_seq = mn - 1
            else:
                last_seq = int(since_seq)
        else:
            last_seq = mx or 0                       # 不带 since_seq = 只要之后的新事件

        def allowed(frame: dict[str, Any]) -> bool:
            if events_f and frame["event"] not in events_f:
                return False
            acc = frame.get("account_id")
            if acc and (not p.allows_account(acc) or ("*" not in accounts_f and acc not in accounts_f)):
                return False
            return not (channels_f and frame.get("channel") and frame["channel"] not in channels_f)

        last_ping = time.monotonic()
        try:
            while True:
                rows = await agent.run_blocking(agent.store.read_snapshot, agent.store.replay_outbox, last_seq, 500)
                for r in rows:
                    last_seq = r["seq"]
                    frame = {"event": r["event"], "seq": r["seq"], "ts": iso8601(r["ts_ms"]), "trace_id": r["trace_id"], "account_id": r["account_id"],
                             "channel": r["channel"], "payload": r["payload"],
                             "replayed": r["seq"] <= subscribed_after}       # 仅 WS 传输层标记，不进入持久 payload
                    if allowed(frame):
                        frame["payload"] = agent.events.live_payload(frame, subscribed_after=subscribed_after)
                        await ws.send_json(frame)
                if time.monotonic() - last_ping >= WS_PING_INTERVAL_S:
                    await ws.send_json({"event": "ping"})
                    last_ping = time.monotonic()
                try:
                    msg = await asyncio.wait_for(ws.receive_text(), timeout=0.2)   # 客户端可重发订阅帧收窄过滤(01 §2.8)
                    try:
                        data = json.loads(msg)
                        if isinstance(data, dict) and "subscribe" in data:
                            s2 = data["subscribe"] or {}
                            events_f, accounts_f, channels_f = set(s2.get("events") or []), set(s2.get("accounts") or ["*"]), set(s2.get("channels") or [])
                    except ValueError:
                        pass
                except asyncio.TimeoutError:
                    pass
        except WebSocketDisconnect:
            return
        except RuntimeError:
            return


def register_webhooks(app, prefix, agent, cfg, _principal):
    # ------------------------------------------------------------------ #94 webhooks CRUD(02 §3.4.6)
    def _webhook_view(row: dict[str, Any]) -> dict[str, Any]:
        return {"id": row["id"], "name": row["name"], "url": row["url"], "secret_ref": row["secret_ref"],
                "events": json.loads(row["events_json"] or '["*"]'), "accounts": json.loads(row["accounts_json"] or '["*"]'),
                "enabled": bool(row["enabled"]), "timeout_ms": row["timeout_ms"], "max_attempts": row["max_attempts"],
                "consecutive_fail": row["consecutive_fail"],
                # ISO(00 §6;R6-62 (f) 的 `*_ms` 例外只有 Account 两键);库列 `dead_ms` 不变,R6-58 (af) PATCH 照旧清它
                "dead_at": iso8601(row["dead_ms"]) if row["dead_ms"] is not None else None,
                "created_at": iso8601(row["created_ms"]), "updated_at": iso8601(row["updated_ms"])}

    def _webhook_or_404(wid: str) -> dict[str, Any]:
        row = agent.store.con.execute("SELECT * FROM webhooks WHERE id=?", (wid,)).fetchone()
        return dict(require_found(row, "webhook 不存在:", wid))

    @app.get(f"{prefix}/settings/webhooks")
    async def list_webhooks(request: Request):
        """#94(列表),级别 A;``secret`` 只回 ``secret_ref``。"""
        _principal(request, "admin")
        rows = [dict(r) for r in agent.store.con.execute("SELECT * FROM webhooks ORDER BY id")]
        return {"ok": True, "data": [_webhook_view(r) for r in rows]}

    @app.post(f"{prefix}/settings/webhooks", status_code=201)
    async def create_webhook(request: Request):
        """#94(建),级别 A:``{name, url, events?, accounts?, timeout_ms?, max_attempts?}`` → **一次性**返回 ``secret``。"""
        p, body = await read_authorized_json(request, _principal, "admin")
        for key in ("name", "url"):
            if not isinstance(body.get(key), str) or not body[key].strip():
                raise invalid_field(f"/{key}", f"bad_{key}", f"{key} 必填")
        reject_invalid(not str(body["url"]).startswith(("http://", "https://")),
                       "/url", "bad_url", "url 须为 http(s)://")
        wid, secret, now = ulid(agent.clock()), ulid() + ulid(), agent.clock()
        await agent.vault.put(f"webhook/{wid}", secret, scope="webhook")
        agent.store.con.execute(
            "INSERT INTO webhooks(id, name, url, secret_ref, events_json, accounts_json, enabled, timeout_ms, max_attempts, "
            "created_ms, updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (wid, body["name"].strip(), body["url"], f"vault://webhook/{wid}",
             json.dumps(body.get("events") or ["*"]), json.dumps(body.get("accounts") or ["*"]),
             1 if body.get("enabled", True) else 0, int(body.get("timeout_ms") or cfg.webhook.webhook_timeout_ms),
             int(body.get("max_attempts") or cfg.webhook.webhook_max_attempts), now, now))
        record_api_audit(agent, p, "settings.update", {"group": "webhooks", "op": "create", "id": wid}, now_ms=now)
        return {"ok": True, "data": _webhook_view(_webhook_or_404(wid)), "secret": secret}   # secret 一次性,不再回读

    @app.patch(f"{prefix}/settings/webhooks/{{webhook_id}}")
    async def patch_webhook(request: Request, webhook_id: str):
        """#94(改),级别 A。🔴 ``enabled=1`` 同时清 ``consecutive_fail``/``dead_ms``(rulings R6-58 (al)):
        死信自动停用后若不清这两列,重新启用的 webhook 会带着旧的失败计数,下一次失败立刻又进死信。"""
        p = _principal(request, "admin")
        _webhook_or_404(webhook_id)
        body = await request.json()
        values = {key: body[key] for key in ("name", "url", "timeout_ms", "max_attempts") if key in body}
        values.update({key + "_json": json.dumps(body[key]) for key in ("events", "accounts") if key in body})
        if "enabled" in body:
            values["enabled"] = int(bool(body["enabled"]))
        if not values:
            raise ApiError(400, "INVALID_ARGS", "没有可改的字段", reason="empty_patch")
        sets = [key + "=?" for key in values]
        if values.get("enabled"):
            sets.extend(("consecutive_fail=0", "dead_ms=NULL"))
        sets.append("updated_ms=?")
        agent.store.con.execute(f"UPDATE webhooks SET {', '.join(sets)} WHERE id=?", [*values.values(), agent.clock(), webhook_id])
        settings_audit(agent, p, "webhooks", "patch", webhook_id, keys=sorted(body))
        return {"ok": True, "data": _webhook_view(_webhook_or_404(webhook_id))}

    @app.delete(f"{prefix}/settings/webhooks/{{webhook_id}}")
    async def delete_webhook(request: Request, webhook_id: str):
        """#94(删),级别 A:连带把该 webhook 还没投的 outbox 副本删掉(否则投递器会一直找不到登记方)。"""
        p = _principal(request, "admin")
        _webhook_or_404(webhook_id)
        with agent.store._tx() as c:
            c.execute("DELETE FROM events_outbox WHERE target=?", (f"webhook:{webhook_id}",))
            c.execute("DELETE FROM webhooks WHERE id=?", (webhook_id,))
        await agent.vault.delete(f"webhook/{webhook_id}")
        settings_audit(agent, p, "webhooks", "delete", webhook_id)
        return {"ok": True, "deleted": True, "id": webhook_id}

    @app.post(f"{prefix}/settings/webhooks/{{webhook_id}}/test")
    async def test_webhook(request: Request, webhook_id: str):
        """#94(测),级别 A:给该 webhook 投一条测试事件(走正常的 outbox → 投递器,**不绕过签名**)。"""
        _principal(request, "admin")
        w = _webhook_or_404(webhook_id)
        now = agent.clock()
        seq = agent.store.insert_outbox_event(event_id=ulid(now), target=f"webhook:{webhook_id}", event="alert",
                                              trace_id=None, account_id=None, channel=None,
                                              payload_json=json.dumps({"code": "WEBHOOK_TEST", "severity": "info",
                                                                       "state": "firing", "subject": "host"}, ensure_ascii=False),
                                              now_ms=now)
        res = await agent.webhooks.deliver_due(now_ms=now)
        row = agent.store.con.execute("SELECT status, last_error FROM events_outbox WHERE seq=?", (seq,)).fetchone()
        return {"ok": True, "id": webhook_id, "url": w["url"], "seq": seq,
                "status": row["status"] if row else None, "last_error": row["last_error"] if row else None, **res}
