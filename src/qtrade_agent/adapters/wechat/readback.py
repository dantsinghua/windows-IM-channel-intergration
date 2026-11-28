from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import math
from datetime import datetime
from typing import Any, Optional

from ...models import Command
from ..base import Account
from .client import WeChatCallFailed, WeChatNotReady
from .normalize import to_message

log = logging.getLogger("qtrade.adapters.wechat")

def _text_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _is_digest(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


class _ReadbackInvalidated(ValueError):
    """An observed contradiction permanently fences this original proof."""

def _timestamp_seconds(value: str | int | float) -> float:
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    return float(value) / (1000 if value > 1e11 else 1)


def _readback_seconds(row: dict[str, Any]) -> Optional[float]:
    value = row.get("time") if row.get("time") is not None else row.get("createTime")
    try:
        if not isinstance(value, str) and type(value) not in (int, float):
            return None
        stamp = _timestamp_seconds(value)
        return stamp if math.isfinite(stamp) and stamp > 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def _valid_confirmation_proof(proof: Any, *, native: str, self_uid: str, text_sha256: str,
                              request_key: str, started_ms: int, now_ms: int) -> bool:
    fields = {"version", "self_uid", "native_pid", "talker", "max_seq", "anchor",
              "captured_at_s", "send_started_at_s", "action_completed_at_s", "text_sha256", "idempotency_key"}
    if (not isinstance(proof, dict) or set(proof) != fields or type(proof["version"]) is not int
            or proof["version"] != 1 or proof["self_uid"] != self_uid or proof["talker"] != native
            or proof["text_sha256"] != text_sha256 or not request_key or proof["idempotency_key"] != request_key
            or type(proof["native_pid"]) is not int or proof["native_pid"] <= 0
            or type(proof["max_seq"]) is not int or proof["max_seq"] < 0
            or type(started_ms) is not int or type(now_ms) is not int or started_ms <= 0):
        return False
    captured, started, completed = (proof[key] for key in
        ("captured_at_s", "send_started_at_s", "action_completed_at_s"))
    if (any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
            for value in (captured, started, completed))
            or not started_ms / 1000 - 1 <= captured <= started <= completed <= now_ms / 1000 + 1
            or now_ms / 1000 - captured > 12 * 3600):
        return False
    anchor = proof["anchor"]
    if anchor is None:
        return proof["max_seq"] == 0
    return (isinstance(anchor, dict) and set(anchor) == {"seq", "time_s", "text_sha256"}
            and type(anchor["seq"]) is int and anchor["seq"] == proof["max_seq"]
            and type(anchor["time_s"]) in (int, float) and math.isfinite(anchor["time_s"])
            and 0 < anchor["time_s"] <= captured + 1
            and _is_digest(anchor["text_sha256"]))

class WechatReadback:
    async def _readback_identity(self, acct: Account) -> Optional[tuple[str, int]]:
        status = await self._client.status()
        native = status.get("wechat") if isinstance(status, dict) else None
        if not isinstance(native, dict):
            return None
        wxid, pid = native.get("wxid"), native.get("pid")
        if (not acct.self_uid or wxid != acct.self_uid or native.get("logged_in") is not True
                or native.get("running") is not True or type(pid) is not int or pid <= 0):
            return None
        return wxid, pid
    async def _current_readback_identity(self, acct):
        try:
            return await self._readback_identity(acct)
        except (WeChatNotReady, WeChatCallFailed):
            return None

    def _readback_record_current(self, acct: Account, trace: str, record: dict[str, Any]) -> bool:
        if record.get("status") != "pending" or self._store.settings_get("wechat.readback." + trace) != record:
            return False
        if (type(record.get("version")) is not int or record["version"] not in (1, 2) or record.get("account_id") != acct.id
                or not acct.self_uid or record.get("self_uid") != acct.self_uid
                or record.get("identity_epoch") != self._store.native_identity(acct.id).get("epoch", 0)):
            return False
        command = self._store.get_command(trace)
        if (command is None or command["account_id"] != acct.id or command["op"] != "send_text"
                or command.get("identity_epoch") != record["identity_epoch"]):
            return False
        key = command.get("idempotency_key")
        if key:
            idem = self._store.idem_get(acct.id, key)
            if not idem or idem.get("trace_id") != trace or idem.get("status") == "IDENTITY_FENCED":
                return False
        if record["version"] == 2:
            try:
                args = json.loads(command["args_json"])
                native = self._native(acct, args["session"])
                digest = record.get("text_sha256")
                # Commands deliberately retain only sha8; Store.bind checks the placeholder's full hash.
                if not _is_digest(digest) or args.get("text_sha8") != digest[:8]:
                    return False
            except (KeyError, TypeError, ValueError, AttributeError):
                return False
            if (record.get("native") != native
                    or not _valid_confirmation_proof(record.get("proof"), native=native, self_uid=acct.self_uid,
                        text_sha256=digest, request_key=key or trace, started_ms=record.get("started_ms"),
                        now_ms=self._poller.clock())):
                return False
        return True

    async def _proof_readback(self, native: str, proof: dict[str, Any]) -> list[dict[str, Any]]:
        """A short page may be byte-truncated: require the final empty page."""
        watermark, anchor = proof["max_seq"], proof["anchor"]
        since = watermark - 1 if watermark > 0 else None
        previous = since if since is not None else -1
        anchor_seen, hits = anchor is None, []
        for _ in range(4):
            rows = await self._client.read(talker=native, since_seq=since, limit=500)
            if not isinstance(rows, list) or len(rows) > 500:
                return []
            if not rows:
                return hits if anchor_seen and len(hits) == 1 else []
            for row in rows:
                if not isinstance(row, dict):
                    return []
                value = row.get("seq")
                if (type(value) not in (int, str) or not str(value).isascii()
                        or not str(value).isdecimal() or str(int(value)) != str(value)):
                    return []
                seq = int(value)
                stamp = _readback_seconds(row)
                body = row.get("content") if row.get("content") is not None else row.get("text")
                digest = _text_digest(body) if isinstance(body, str) else None
                if (seq <= previous or row.get("talker") != native
                        or row.get("ext_msg_id") not in (None, f"{native}:{seq}")
                        or stamp is None or stamp > self._poller.clock() / 1000 + 1):
                    return []
                previous = seq
                if anchor is not None and seq == watermark:
                    if stamp != anchor["time_s"] or digest != anchor["text_sha256"]:
                        raise _ReadbackInvalidated("anchor_changed")
                    anchor_seen = True
                own = row.get("isSelf") if "isSelf" in row else row.get("is_self")
                if (seq > watermark and own is True and type(row.get("type")) is int and row["type"] == 1
                        and digest == proof["text_sha256"] and stamp >= math.floor(proof["send_started_at_s"])
                        and stamp <= proof["action_completed_at_s"] + 1):
                    hits.append(row)
                    if len(hits) > 1:
                        raise _ReadbackInvalidated("ambiguous_candidate")
            since = previous
        return []  # A bounded prefix is not proof of a unique candidate.

    async def _ingest_readback(self, acct: Account, trace: str, record: dict[str, Any]) -> bool:
        """Fetch the exact native ID; request bodies and current time are never evidence."""
        if not self._readback_record_current(acct, trace, record):
            return False
        native, ext = record.get("native"), record.get("ext")
        started_ms = record.get("started_ms")
        if not isinstance(native, str) or type(started_ms) is not int:
            return False
        try:
            identity = await self._readback_identity(acct)
            if identity is None:
                return False
            if record["version"] == 2:
                proof = record["proof"]
                if identity != (proof["self_uid"], proof["native_pid"]):
                    return False
                rows = await asyncio.wait_for(self._proof_readback(native, proof),
                    timeout=self._poller.cfg.bus.confirm_timeout_wechat_ms / 1000)
                if len(rows) != 1:
                    return False
                raw_seq = str(rows[0]["seq"])
                ext = f"{native}:{raw_seq}"
            else:
                if not isinstance(ext, str):
                    return False
                prefix, _, raw_seq = ext.rpartition(":")
                if prefix != native or not raw_seq.isdigit() or str(int(raw_seq)) != raw_seq or int(raw_seq) <= 0:
                    return False
                rows = await self._client.read(talker=native, since_seq=int(raw_seq) - 1, limit=2)
            if await self._readback_identity(acct) != identity:
                return False
            hits = []
            for row in rows:
                own = row.get("isSelf") if "isSelf" in row else row.get("is_self")
                native_seq = row.get("seq")
                if (row.get("talker") != native or type(native_seq) is bool
                        or not isinstance(native_seq, (int, str)) or str(native_seq) != raw_seq
                        or row.get("ext_msg_id") not in (None, ext) or own is not True
                        or type(row.get("type")) is not int or row["type"] != 1):
                    continue
                body = row.get("content") if row.get("content") is not None else row.get("text")
                if (not isinstance(body, str)
                        or _text_digest(body) != record.get("text_sha256")):
                    continue
                stamp = row.get("time") if row.get("time") is not None else row.get("createTime")
                if isinstance(stamp, bool) or not isinstance(stamp, (int, float, str)):
                    continue
                seconds = _timestamp_seconds(stamp)
                if (not math.isfinite(seconds) or seconds <= 0 or seconds < started_ms // 1000
                        or seconds > self._poller.clock() / 1000 + 1):
                    continue
                hits.append(row)
            if len(hits) != 1 or not self._readback_record_current(acct, trace, record):
                return False
            msg = to_message(acct.id, hits[0], self_uid=acct.self_uid, self_nick=acct.self_nick)
            msg._native_account_uid = identity[0]
            from ...mail.delivery import plan_for
            frames = []
            bound = self._store.bind_wechat_readback(trace, msg, now_ms=self._poller.clock(),
                readback_record=record, plan=plan_for(self._store, late_after_s=self._poller.cfg.messages.late_after_s),
                committed_frames=frames)
            if bound is None:
                return False
            self._poller.events.publish_committed(frames)
            return True
        except _ReadbackInvalidated as error:
            key = "wechat.readback." + trace
            if record.get("status") == "pending":
                self._store.settings_swap(key, json.dumps(record, ensure_ascii=False),
                                          {**record, "status": "invalidated", "reason": str(error)},
                                          actor="system:wechat_adapter", now_ms=self._poller.clock())
            log.info("wechat late confirmation exit=%s", error)
            return False
        except (WeChatNotReady, WeChatCallFailed, ValueError, TypeError, OverflowError, OSError, asyncio.TimeoutError):
            return False

    async def _confirm_probe(self, acct: Account, cmd: Command) -> bool:
        trace = cmd.trace_id or ""
        if cmd.idempotency_key:
            idem = self._store.idem_get(acct.id, cmd.idempotency_key)
            if idem is None or idem.get("status") == "IDENTITY_FENCED":
                return False
            trace = idem.get("trace_id") or ""
        row = self._store.confirmed_outbound_for_trace(trace) if trace else None
        return bool(row and row["account_id"] == acct.id and row["source"] == "chatlog"
                    and row["confirmed_by"] == "chatlog"
                    and row["session_id"] == f"{acct.id}:{self._native(acct, cmd.args['session'])}"
                    and row["text"] == cmd.args.get("text"))

    async def _poll_readback(self, acct: Account, *, only_sessions: Optional[list[str]] = None) -> None:
        await self._poller.poll(self._view(acct), only_sessions)
        pending = []
        for entry in self._store.settings_list_prefix("wechat.readback."):
            record = entry["value"]
            if (isinstance(record, dict) and record.get("status") == "pending" and record.get("account_id") == acct.id
                    and self._readback_record_current(acct, entry["key"][len("wechat.readback."):], record)):
                pending.append(entry)
        if not pending:
            return
        cursor_key = "wechat.readback_cursor." + acct.id
        epoch = self._store.native_identity(acct.id).get("epoch", 0)
        cursor = self._store.settings_get(cursor_key)
        last_key, end_key = "", pending[-1]["key"]
        if (isinstance(cursor, dict) and cursor.get("self_uid") == acct.self_uid
                and cursor.get("identity_epoch") == epoch
                and isinstance(cursor.get("last_key"), str) and isinstance(cursor.get("end_key"), str)):
            last_key, end_key = cursor["last_key"], cursor["end_key"]
        # A fixed round boundary prevents new arrivals from postponing the wrap forever.
        remaining = [entry for entry in pending if last_key < entry["key"] <= end_key]
        if not remaining:
            remaining = pending
            end_key = pending[-1]["key"]
        for entry in remaining[:4]:
            # Persist scheduling before I/O so a restart resumes after this attempt.
            self._store.settings_set(cursor_key, {"self_uid": acct.self_uid, "identity_epoch": epoch,
                                                  "last_key": entry["key"], "end_key": end_key},
                                     actor="system:wechat_adapter", now_ms=self._poller.clock())
            await self._ingest_readback(acct, entry["key"][len("wechat.readback."):], entry["value"])
