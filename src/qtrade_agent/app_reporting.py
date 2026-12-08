"""Identity checks and published views for the institution reporting host."""
from __future__ import annotations

import base64
import json
from .adapters.base import Account
from .adapters.wechat.client import WeChatDirectoryInvalid

class ReportingProviders:
    def _xunjia_org_config(self, uid):
        from pathlib import Path
        return str(Path(self.data_dir) / "organization" / (uid + ".json"))

    def _xunjia_org_source_identity(self, row):
        from .adapters.qidian.org import OrgReadError
        if not hasattr(self, "store"):
            return None  # A supplied local-file source has no native account registry.
        uid = str(row.get("self_uid") or "")
        active = [item for item in self.store.list_accounts(channel="qidian")
                  if item.get("enabled", True) and not item.get("deleted_ms")
                  and item.get("state") in ("running", "degraded") and item.get("self_uid")]
        matches = [item for item in active if str(item["self_uid"]) == uid]
        if len(matches) > 1:
            raise OrgReadError("ORG_ACCOUNT_SOURCE_CONFLICT")
        if not matches or matches[0]["id"] != row.get("id"):
            raise OrgReadError("ORG_ACCOUNT_SOURCE_CHANGED")
        current = matches[0]
        def serial(item):
            return item.get("adb_serial") or f"127.0.0.1:{16000 + int(item['seq'])}"
        target_serial = serial(current)
        for item in active:
            if item["id"] == current["id"]:
                continue
            same_container_id = bool(current.get("container_id")) and current["container_id"] == item.get("container_id")
            same_container_name = bool(current.get("container_name")) and current["container_name"] == item.get("container_name")
            if serial(item) == target_serial or same_container_id or same_container_name:
                raise OrgReadError("ORG_NATIVE_SOURCE_ACCOUNT_CONFLICT")
        return (current["id"], uid, target_serial, current.get("container_id"), current.get("container_name"),
                current.get("created_ms"), current.get("last_started_ms"))

    async def _xunjia_institution_presence(self, row):
        if row.get("channel") == "wechat":
            if self.accounts.busy(row["id"]):
                return {"state": "unknown", "code": "NATIVE_ACCOUNT_OPERATION_IN_PROGRESS"}
            report = await self.wechat_client.status()
            native = report.get("wechat", {})
            chatlog = report.get("chatlog", {})
            uid = native.get("wxid")
            if uid and uid != str(row["self_uid"]):
                return {"state": "offline", "code": "NATIVE_ACCOUNT_CHANGED", "self_uid": uid}
            if native.get("running") is False or native.get("logged_in") is False:
                return {"state": "offline", "code": "NATIVE_ACCOUNT_OFFLINE"}
            ready = (report.get("enabled") is True and native.get("running") is True
                     and native.get("logged_in") is True and uid == str(row["self_uid"])
                     and chatlog.get("running") is True and chatlog.get("key_ok") is True)
            return {"state": "online" if ready else "unknown", "self_uid": uid,
                    "code": "NATIVE_PRESENCE_CONFIRMED" if ready else "NATIVE_PRESENCE_UNVERIFIED"}
        from .adapters.qidian.presence import NativePresenceProbe
        if self.accounts.busy(row["id"]):return {"state":"unknown","code":"NATIVE_ACCOUNT_OPERATION_IN_PROGRESS"}
        return await NativePresenceProbe(self.qidian_ui,clock=lambda:self.clock()/1000)(row)

    def _xunjia_institution_history_source(self, row):
        if row.get("state") not in ("running","degraded") or not row.get("self_uid"):
            raise RuntimeError("collector_history_account_not_running")
        account=Account(id=row["id"],channel="qidian",state=row["state"],self_uid=row["self_uid"],
            extra={"adb_serial":row.get("adb_serial") or f"127.0.0.1:{16000+int(row['seq'])}"})
        return self._maindb_for_uid(str(row["self_uid"]),account)

    async def _xunjia_wechat_directory(self, row):
        # The session endpoint belongs to the native login, so fence both reads.
        session_limit = 5000
        for before in (True, False):
            presence = await self._xunjia_institution_presence(row)
            current = self.store.get_account(row["id"])
            if (presence.get("state") != "online" or not current
                    or current.get("self_uid") != row.get("self_uid")):
                raise RuntimeError("collector_directory_native_identity_unverified")
            if before:
                sessions = await self.wechat_client.sessions(limit=session_limit)
        if len(sessions) >= session_limit:
            error = RuntimeError("WECHAT_DIRECTORY_TRUNCATED")
            error.code = "WECHAT_DIRECTORY_TRUNCATED"
            raise error
        return sessions

    def _xunjia_institution_media(self, event):
        import hashlib
        import mimetypes
        row = self.store.get_message(event.get("native_message_id"))
        items = json.loads(row["media_json"]) if row else event.get("media", [])
        from relay.gateway_paths import MAX_FILE_BYTES
        attachments, media, blobs = [], [], {}
        for item in items:
            descriptor = dict(item)
            mid = descriptor.get("media_id")
            stored = self.media.get(mid) if type(mid) is int else None
            origin = {}
            if stored and stored.get("origin_json"):
                try:
                    parsed_origin = json.loads(stored["origin_json"])
                    if isinstance(parsed_origin, dict):
                        origin = parsed_origin
                except (TypeError, ValueError):
                    origin = {}
            quality = descriptor.get("quality") or origin.get("quality")
            if stored and stored.get("fail_reason") == "wechat_media_thumbnail_only":
                quality = "thumb"
            if quality not in ("original", "hd", "thumb"):
                quality = None
            raw = (self.media.read_file(mid)
                   if quality != "thumb" and stored and type(stored.get("size")) is int and 0 < stored["size"] <= MAX_FILE_BYTES
                   else None)
            if raw:
                sha = hashlib.sha256(raw).hexdigest()
                mime = stored.get("mime") if stored else None
                extension = mimetypes.guess_extension(mime or "") or ".bin"
                attachment = {"name": descriptor.get("name") or sha + extension, "sha256": sha, "size": len(raw)}
                if isinstance(mime, str) and mime.startswith("image/"):
                    attachment["mime"] = mime
                eff_quality = (quality if quality in ("original", "hd")
                               else ("original" if (isinstance(mime, str) and mime.startswith("image/"))
                                     or descriptor.get("kind") == "image" else None))
                if eff_quality in ("original", "hd"):
                    attachment["quality"] = eff_quality
                    descriptor["quality"] = eff_quality
                if len(raw) <= 2 * 1024 * 1024:
                    attachment["content_base64"] = base64.b64encode(raw).decode("ascii")
                else:
                    blobs[sha] = raw
                attachments.append(attachment)
                descriptor.update(state="ready", sha256=sha, size=len(raw))
                if isinstance(mime, str) and mime.startswith("image/"):
                    descriptor["mime"] = mime
            else:
                if quality == "thumb":
                    descriptor["state"] = "pending"
                    descriptor["quality"] = "thumb"
                else:
                    st = stored.get("status", "pending") if stored else "pending"
                    descriptor["state"] = (st if st in ("pending", "ready", "failed", "skipped_oversize", "skipped_policy")
                                           else "pending")
            media.append(descriptor)
        state = "pending" if len(attachments) != len(media) else ("chunked" if blobs else "ready")
        return {"attachments": attachments, "media": media, "media_state": state, "_media_blobs": blobs}

def session_contacts(sessions, file_helper_name):
    contacts = []
    for item in sessions:
        native = item.get("userName") or item.get("talker") or item.get("native_id") or item.get("id")
        if not isinstance(native, str) or not native.strip():
            continue
        peer = "wxpeer-" + base64.urlsafe_b64encode(native.encode()).decode("ascii").rstrip("=")
        name = item.get("display_name")
        if not isinstance(name, str) or not name.strip():
            name = native if native.endswith("@chatroom") else str(
                item.get("remark") or item.get("nickName") or item.get("name") or native)
        if native == "filehelper" and name == native:
            name = file_helper_name
        contacts.append({"peer_id": peer, "native_id": native, "name": name,
                         "kind": "group" if native.endswith("@chatroom") else "private"})
    if sessions and not contacts:
        raise WeChatDirectoryInvalid()
    return contacts
