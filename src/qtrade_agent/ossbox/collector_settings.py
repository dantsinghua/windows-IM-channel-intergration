"""Collector-owned configuration and unpublished directory preview.

Saving here does not edit a trader's connection, change a binding, publish a
directory, or enable native sending. The peer discovery contract is pending.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from uuid import uuid4

from ..vault_client import VaultUnavailable
from .object_io import ObjectIO
from .errors import OssboxSettingsError
from .collector_fields import (
    _IDENT, INPUT_FIELDS, PUBLIC_FIELDS, TLS_FIELDS, public_catalog, public_values, validate_gateway_fields,
)

SETTINGS_KEY = "collector.reporting"
IDENTITY_KEY = "collector.identity"
CLEANUP_KEY = "internal.collector_reporting.credential_cleanup"
_JOURNAL_UNAVAILABLE = "Collector credential write blocked; cleanup deferred because the recovery journal is unavailable"
_REVISION = re.compile(r"[0-9a-f]{32}")
log = logging.getLogger(__name__)


def _credential_name(revision):
    return f"settings/collector-reporting/{revision}/credentials"


class CollectorReportingSettings:
    state = "pending_alignment"
    applied_revision = None
    baseline_revision = None

    def __init__(self, store, vault, seed=None):
        self.store, self.vault = store, vault
        self._seed = dict(seed or {})
        self._lock = asyncio.Lock()
        self._io = ObjectIO()
        self._credentials_unavailable = False
        identity = store.settings_get(IDENTITY_KEY)
        if identity is None:
            proposed = self._seed.get("workbench_id", "")
            identity = {"workbench_id": proposed if isinstance(proposed, str) and _IDENT.fullmatch(proposed) else uuid4().hex}
            store.settings_set(IDENTITY_KEY, identity, actor="collector-identity")
        if (not isinstance(identity, dict) or not isinstance(identity.get("workbench_id"), str)
                or not _IDENT.fullmatch(identity["workbench_id"])):
            raise OssboxSettingsError("collector_configuration_invalid", unavailable=True)
        self.workbench_id = identity["workbench_id"]

    def saved(self):
        try:
            value = self.store.settings_get(SETTINGS_KEY)
            if value is None:
                return None
            revision = value["revision"]
            if (not _REVISION.fullmatch(revision)
                    or value["workbench_id"] != self.workbench_id
                    or value["credentials_ref"] != "vault://" + _credential_name(revision)):
                raise ValueError()
            public_values(value, stored_draft=True)
            return value
        except (KeyError, TypeError, ValueError):
            raise OssboxSettingsError("collector_configuration_invalid", unavailable=True) from None

    def view(self):
        saved = self.saved()
        source = saved or self._seed
        has_keys = (bool(saved) or bool(source.get("key") and source.get("sm4_key"))) and not self._credentials_unavailable
        public = {key: source.get(key, "") for key in ("workbench_name", "base_url")}
        try:
            public_values(public)
            configured = has_keys
        except OssboxSettingsError:
            configured = False
        return {**{k:source[k] for k in TLS_FIELDS if source.get(k)}, "workbench_id": self.workbench_id, **public,
                "saved": saved is not None, "configured": configured,
                "key_configured": has_keys, "sm4_key_configured": has_keys}

    async def view_async(self):
        async with self._lock:
            await self._finish_credential_cleanup()
        if self.saved():
            try:
                await self._credentials()
            except OssboxSettingsError as exc:
                return {**self.view(), "configured": False, "credential_error": exc.reason}
        return self.view()

    async def _credentials(self):
        saved = self.saved()
        if saved is None:
            return {key: self._seed.get(key) for key in ("key", "sm4_key")}
        try:
            raw = await self.vault.read(saved["credentials_ref"])
            values = json.loads(raw) if raw is not None else None
            if (not isinstance(values, dict) or set(values) != {"key", "sm4_key"}
                    or not isinstance(values["key"], str) or not values["key"]
                    or not isinstance(values["sm4_key"], str) or len(values["sm4_key"].encode("utf-8")) != 16):
                raise ValueError()
            self._credentials_unavailable = False
            return values
        except VaultUnavailable:
            raise OssboxSettingsError("vault_unavailable", unavailable=True) from None
        except (ValueError, TypeError, UnicodeError):
            self._credentials_unavailable = True
            raise OssboxSettingsError("collector_credentials_missing", unavailable=True) from None

    async def _prepare(self, body):
        if not isinstance(body, dict) or set(body) - INPUT_FIELDS:
            raise OssboxSettingsError("collector_unknown_field")
        source = self.saved() or self._seed
        public = public_values({key: body.get(key, source.get(key, "")) for key in PUBLIC_FIELDS})
        replace_pair = {"key", "sm4_key"} <= body.keys()
        secret = {} if replace_pair else await self._credentials()
        secret.update({key: body[key] for key in ("key", "sm4_key") if replace_pair or key in body})
        validate_gateway_fields(public, secret)
        return public, secret

    async def _recover_credentials(self, *, actor):
        pending = self.store.settings_get(CLEANUP_KEY)
        if pending is None:
            return {}
        if not isinstance(pending, dict) or any(
                not isinstance(revision, str) or not _REVISION.fullmatch(revision) or type(confirmed) is not bool
                for revision, confirmed in pending.items()):
            raise OssboxSettingsError("collector_configuration_invalid", unavailable=True)
        active = {(self.saved() or {}).get("revision"), self.applied_revision}
        remaining = {revision: confirmed for revision, confirmed in pending.items() if revision not in active}
        for revision, confirmed in tuple(remaining.items()):
            name = _credential_name(revision)
            try:
                if not confirmed:
                    # A timed-out PUT may still commit. An absent entry cannot
                    # clear its intent until its write has been observed.
                    if not await self.vault.exists(name):
                        continue
                    remaining[revision] = True
                    self.store.settings_set(CLEANUP_KEY, dict(remaining), actor=actor)
                await self.vault.delete(name)
            except Exception:
                log.warning("Unused collector credential cleanup deferred")
                break
            del remaining[revision]
        if remaining != pending:
            self.store.settings_set(CLEANUP_KEY, remaining or None, actor=actor)
        return remaining

    async def _finish_credential_cleanup(self):
        try:
            await self._recover_credentials(actor="collector-credential-cleanup")
        except Exception:
            log.warning("Unused collector credential cleanup deferred")

    async def save(self, body, *, actor):
        async with self._lock:
            public, secret = await self._prepare(body)
            previous = self.saved()
            if previous and public == public_values(previous, stored_draft=True):
                try:
                    if secret == await self._credentials():
                        await self._finish_credential_cleanup()
                        return
                except OssboxSettingsError as exc:
                    if exc.reason != "collector_credentials_missing" or not {"key", "sm4_key"} <= body.keys():
                        raise
            try:
                pending = await self._recover_credentials(actor=actor)
            except OssboxSettingsError:
                raise
            except Exception:
                log.warning(_JOURNAL_UNAVAILABLE)
                raise OssboxSettingsError("collector_save_failed", unavailable=True) from None
            revision = uuid4().hex
            name = _credential_name(revision)
            # Record the intent before writing to Vault, so a failed or interrupted
            # settings commit leaves enough information to compensate after restart.
            try:
                self.store.settings_set(CLEANUP_KEY, {**pending, revision: False}, actor=actor)
            except Exception:
                log.warning(_JOURNAL_UNAVAILABLE)
                raise OssboxSettingsError("collector_save_failed", unavailable=True) from None
            try:
                await self.vault.put(name, json.dumps(secret, ensure_ascii=False), scope="other")
            except VaultUnavailable:
                raise OssboxSettingsError("vault_unavailable", unavailable=True) from None
            try:
                self.store.settings_set(CLEANUP_KEY, {**pending, revision: True}, actor=actor)
                self.store.settings_set(SETTINGS_KEY, {**public, "workbench_id": self.workbench_id,
                    "revision": revision, "credentials_ref": "vault://" + name}, actor=actor)
            except Exception:
                await self._finish_credential_cleanup()
                raise OssboxSettingsError("collector_save_failed", unavailable=True) from None
            self._credentials_unavailable = False
            try:
                self.store.settings_set(CLEANUP_KEY, pending or None, actor=actor)
            except Exception:
                log.warning("Unused collector credential cleanup deferred")

    async def test(self, body):
        async with self._lock:
            public, secret = await self._prepare(body)
        try:
            from relay.file_gateway import GatewayAuth
            auth = GatewayAuth(secret["key"], secret["sm4_key"].encode("utf-8"))
            from relay.file_gateway_connection import connection_client
            from relay.gateway_paths import DIRECTORY_PATH
            client = connection_client(dict(public), auth, path=DIRECTORY_PATH)
            pending = await asyncio.wait_for(self._io.run(client.pending), timeout=15)
        except TimeoutError:
            raise OssboxSettingsError("collector_test_timeout", unavailable=True) from None
        except Exception as exc:
            reason = getattr(exc, "code", "").lower() if getattr(exc, "code", "").startswith(("FILE_AUTH_", "FILE_TLS_")) else "collector_test_unavailable"
            raise OssboxSettingsError(reason, unavailable=True) from None
        return {"authenticated": True, "carrier": "its-relay", "pending": pending, "token_generated": True}

    def catalog(self):
        return public_catalog(self)
