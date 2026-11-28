"""Field validation and unpublished account projection for collector settings."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .errors import OssboxSettingsError

_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
TLS_FIELDS = ("client_cert_file", "client_key_file", "ca_file")
PUBLIC_FIELDS = ("workbench_name", "base_url", *TLS_FIELDS)
INPUT_FIELDS = frozenset((*PUBLIC_FIELDS, "key", "sm4_key"))

def public_values(values, *, stored_draft=False):
    # A stored draft may be displayed for explicit correction. Every save,
    # authentication test and runtime application uses the current URL contract.
    name, base = values.get("workbench_name"), values.get("base_url")
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 128
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise OssboxSettingsError("collector_workbench_name_invalid")
    if not isinstance(base, str) or len(base) > 2048:
        raise OssboxSettingsError("collector_url_invalid")
    try:
        base = base.strip().rstrip("/")
        url = urlsplit(base)
        if (url.scheme not in ("https", "http") or not url.hostname
                or (not stored_draft and (url.scheme != "https" or url.path not in ("", "/")))
                or url.username is not None or url.password is not None
                or "?" in base or "#" in base or "%" in url.path
                or ".." in url.path.split("/") or any(c.isspace() for c in base)
                or url.path.rstrip("/").endswith("/api/files")):
            raise ValueError()
        _ = url.port
    except ValueError:
        raise OssboxSettingsError("collector_url_invalid") from None
    public = {"workbench_name": name.strip(), "base_url": base}
    for field in TLS_FIELDS:
        value = values.get(field)
        if value in (None, ""):
            continue
        if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
            raise OssboxSettingsError("file_tls_path_invalid")
        public[field] = value
    return public

def validate_gateway_fields(public, secret):
    key, sm4 = secret.get("key"), secret.get("sm4_key")
    try:
        if not isinstance(key, str) or not key or len(key.encode("utf-8")) > 4096:
            raise OssboxSettingsError("file_auth_key_invalid")
        if not isinstance(sm4, str) or len(sm4.encode("utf-8")) != 16:
            raise OssboxSettingsError("file_auth_sm4_length_invalid")
    except UnicodeError:
        raise OssboxSettingsError("collector_credentials_missing") from None
    if any(public.get(k) for k in TLS_FIELDS) or urlsplit(public["base_url"]).hostname == "its-relay.yingmi.cn":
        try:
            from relay.file_gateway import GatewayAuth
            from relay.file_gateway_connection import connection_client
            connection_client(public, GatewayAuth(key, sm4.encode("utf-8")))
        except Exception as exc:
            code = getattr(exc, "code", "FILE_TLS_CONFIG_INVALID")
            raise OssboxSettingsError(code.lower()) from None

def public_catalog(settings):
    from relay.gateway_paths import account_paths, DIRECTORY_PATH
    accounts = []
    for row in settings.store.list_accounts():
        channel = row.get("channel")
        if channel not in ("qidian", "wechat"):
            continue
        uid, slot = str(row.get("self_uid") or ""), str(row["id"])
        if row.get("state") == "deleted" or not _IDENT.fullmatch(uid) or not _IDENT.fullmatch(slot):
            continue
        accounts.append({"account_id": slot, "account_uid": uid, "channel": channel,
                         "account_nick": row.get("self_nick") or row.get("label") or "", "collector_id": slot,
                         "paths": account_paths(settings.workbench_id, uid, channel=channel)})
    return {"workbench_id": settings.workbench_id, "workbench_name": settings.view()["workbench_name"],
            "index_path": DIRECTORY_PATH,
            "accounts": sorted(accounts, key=lambda row: (row["channel"], row["account_uid"], row["account_id"])),
            "published": False, "alignment_required": True}
