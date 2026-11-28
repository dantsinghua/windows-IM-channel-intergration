from __future__ import annotations
from typing import Any, Optional

from ..serialize import json_column
from ..http import ApiError, Request, invalid_field, reject_invalid, require_found, read_authorized_json
from .. import routes_ext as extension
from ...ids import ulid
from ..routes_ext import _audit


def register(app, agent, P, principal, json_or_empty):
    # ================================================================== #90~#93 调用方令牌
    CLIENT_LEVELS = ("read", "write", "admin")

    CLIENT_AUTH_KINDS = ("bearer", "hmac")

    BUILTIN_APP_IDS = ("console",)         # P-15:控制台内置调用方,吊销它等于把自己锁在门外

    #: #92 宽限期登记:**单键 map** `{app_id: {old_hash, until_ms}}`(鉴权侧 `_grace_client` 一次读完,
    #: 不必为查一次宽限去扫 settings 的键前缀)
    GRACE_KEY = "api_clients.grace"

    def _grace_put(app_id: str, blob: Optional[dict[str, Any]], actor: str) -> None:
        grace = agent.store.settings_get(GRACE_KEY) or {}
        if not isinstance(grace, dict):
            grace = {}
        now = agent.clock()
        grace = {k: v for k, v in grace.items()                         # 顺手把过期项清掉,免得越积越多
                 if isinstance(v, dict) and int(v.get("until_ms") or 0) > now and k != app_id}
        if blob is not None:
            grace[app_id] = blob
        agent.store.settings_set(GRACE_KEY, grace, actor=actor)

    def _client_view(row: dict[str, Any]) -> dict[str, Any]:
        """**不含 secret**(连 ``secret_hash`` 都不出表,#90 逐字)。"""
        return {"app_id": row["app_id"], "name": row["name"], "auth_kind": row["auth_kind"], "level": row["level"],
                "ip_allow": json_column(row, "ip_allow_json", []), "allow_ops": json_column(row, "allow_ops_json", ["*"]),
                "allow_accounts": json_column(row, "allow_accounts_json", ["*"]), "rate_per_min": row["rate_per_min"],
                "api_version_min": row["api_version_min"], "enabled": bool(row["enabled"]),
                "secret_ref": row.get("secret_ref"), "builtin": row["app_id"] in BUILTIN_APP_IDS,
                "created_at": extension._iso(row["created_ms"]), "updated_at": extension._iso(row["updated_ms"]),
                "last_used_at": extension._iso(row.get("last_used_ms")), "revoked_at": extension._iso(row.get("revoked_ms"))}

    def _client_or_404(app_id: str) -> dict[str, Any]:
        return require_found(agent.store.api_client_get(app_id), "调用方不存在:", app_id)

    @app.get(f"{P}/settings/api-clients")
    async def list_api_clients(request: Request, include_revoked: bool = False):
        """#90,级别 A:列表(**不含 secret**)。缺省不列已吊销的,``?include_revoked=true`` 才带上。"""
        principal(request, "admin")
        return {"ok": True, "data": [_client_view(r) for r in agent.store.api_clients_list(include_revoked=include_revoked)]}

    @app.post(f"{P}/settings/api-clients", status_code=201)
    async def create_api_client(request: Request):
        """#91,级别 A:``{name, auth_kind?, level, ip_allow?, allow_ops?, allow_accounts?, rate_per_min?, api_version_min?}``
        → **一次性**返回 ``token``(bearer)或 ``secret``(hmac,同时写 Vault ``api/<app_id>`` 并落 ``secret_ref``)。
        库里只留 ``sha256``,**此后再也读不回明文**。"""
        p, body = await read_authorized_json(request, principal, "admin", json_or_empty)
        name = body.get("name")
        reject_invalid(not isinstance(name, str) or not name.strip(), "/name", "bad_name", "name 必填")
        level = body.get("level")
        if level not in CLIENT_LEVELS:
            raise invalid_field("/level", "bad_level", f"level 须为 {'|'.join(CLIENT_LEVELS)}")
        auth_kind = body.get("auth_kind") or "bearer"
        if auth_kind not in CLIENT_AUTH_KINDS:
            raise invalid_field("/auth_kind", "bad_auth_kind", f"auth_kind 须为 {'|'.join(CLIENT_AUTH_KINDS)}")
        for key in ("ip_allow", "allow_ops", "allow_accounts"):
            v = body.get(key)
            if v is not None and (not isinstance(v, list) or any(not isinstance(x, str) for x in v)):
                raise invalid_field(f"/{key}", f"bad_{key}", f"{key} 须为字符串数组")
        app_id = body.get("app_id") or f"app-{ulid(agent.clock())[-10:].lower()}"
        reject_invalid(not isinstance(app_id, str) or not app_id.strip(), "/app_id", "bad_app_id", "app_id 须为非空字符串")
        if agent.store.api_client_get(app_id) is not None:
            raise invalid_field("/app_id", "app_id_taken", f"app_id 已存在:{app_id}")
        secret = ulid() + ulid()
        secret_ref = None
        if auth_kind == "hmac":
            await agent.vault.put(f"api/{app_id}", secret, scope="api")      # HMAC 验签要明文 ⇒ 存 Vault
            secret_ref = f"vault://api/{app_id}"
        row = agent.store.api_client_create(app_id=app_id, name=name.strip(), auth_kind=auth_kind, level=level,
                                            token=secret, ip_allow=body.get("ip_allow"), allow_ops=body.get("allow_ops"),
                                            allow_accounts=body.get("allow_accounts"),
                                            rate_per_min=int(body.get("rate_per_min") or 120),
                                            api_version_min=int(body.get("api_version_min") or 1),
                                            secret_ref=secret_ref, now_ms=agent.clock())
        _audit(agent, p, "settings.update", detail={"group": "api_clients", "op": "create", "app_id": app_id, "level": level})
        # 🔴 形状按 §3.4 R6-55 **单一形状**:#91 的响应列是字面键集(「一次性返回 `token` 或 `secret`」)、
        #    `ApiClient` 不在 00 §7 的对象清单里 ⇒ **顶层平铺 + `ok`**,不包 `data`。
        #    此前「行包 `data`、明文令牌放顶层」两种形状各占一半,客户端「有 data 就返回 data」这一跳会把
        #    **只下发一次**的明文令牌丢掉(独立复测 N-1,P0)。
        out = {"ok": True, **_client_view(row)}
        out["secret" if auth_kind == "hmac" else "token"] = secret            # 一次性下发,不再回读
        return out

    @app.post(f"{P}/settings/api-clients/{{app_id}}/rotate")
    async def rotate_api_client(request: Request, app_id: str):
        """#92,级别 A:轮换,**旧凭据宽限 `grace_minutes`(默认 10)**。

        库里只有一列 ``secret_hash`` ⇒ 旧 hash 与到期时刻落 ``settings['api_clients.grace.<app_id>']``,
        鉴权时由 ``_principal_from_token`` 兜底认一次(过期即失效)。"""
        p = principal(request, "admin")
        row = _client_or_404(app_id)
        if row.get("revoked_ms"):
            raise ApiError(409, "NOT_APPLICABLE", f"调用方已吊销,不能轮换:{app_id}", reason="client_revoked")
        body = await json_or_empty(request)
        grace_minutes = body.get("grace_minutes", 10)
        reject_invalid(not isinstance(grace_minutes, int) or isinstance(grace_minutes, bool) or not (0 <= grace_minutes <= 1440),
                       "/grace_minutes", "bad_grace_minutes", "grace_minutes 须为 0~1440 的整数")
        secret = ulid() + ulid()
        now = agent.clock()
        old_hash = agent.store.api_client_rotate(app_id, secret, now_ms=now)
        if row["auth_kind"] == "hmac":
            await agent.vault.put(f"api/{app_id}", secret, scope="api")
        _grace_put(app_id, {"old_hash": old_hash, "until_ms": now + grace_minutes * 60_000}
                   if (grace_minutes > 0 and old_hash) else None, p.actor)
        _audit(agent, p, "settings.update", detail={"group": "api_clients", "op": "rotate", "app_id": app_id,
                                             "grace_minutes": grace_minutes})
        # 形状同 #91(R6-55 单一形状:顶层平铺,不包 `data`)—— 轮换回的也是只此一次的明文凭据。
        out = {"ok": True, **_client_view(_client_or_404(app_id)), "grace_minutes": grace_minutes,
               "grace_until": extension._iso(now + grace_minutes * 60_000) if grace_minutes > 0 else None}
        out["secret" if row["auth_kind"] == "hmac" else "token"] = secret
        return out

    @app.delete(f"{P}/settings/api-clients/{{app_id}}")
    async def revoke_api_client(request: Request, app_id: str):
        """#93,级别 A:吊销(行保留、``enabled=0`` + ``revoked_ms``,审计要能回指)。
        内置 ``console`` 不可吊销 —— 吊了控制台自己就再也连不上(P-15)。"""
        p = principal(request, "admin")
        _client_or_404(app_id)
        if app_id in BUILTIN_APP_IDS:
            raise ApiError(409, "NOT_APPLICABLE", f"内置调用方不可吊销:{app_id}", reason="builtin_readonly")
        revoked = agent.store.api_client_revoke(app_id, now_ms=agent.clock())
        _grace_put(app_id, None, p.actor)                                       # 吊销即刻掐断宽限期
        _audit(agent, p, "settings.update", detail={"group": "api_clients", "op": "revoke", "app_id": app_id})
        return {"ok": True, "revoked": revoked, "app_id": app_id}
