"""Authorized WeChat fact capture, independent from native sending controls."""
from __future__ import annotations
import asyncio
import base64
from contextlib import closing, contextmanager, nullcontext
import errno
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
import uuid

from ..wechat_uplink import WechatUplinkPaused, wechat_uplink
from relay.gateway_paths import CHUNK_BYTES
from relay.protocol import ProtocolError, canonical, digest
from relay.wechat_capture import (LEASE_SECONDS, capture_id, capture_paths,
                                 load_grants_file, make_payload, peer_for, validate_payload)
from .capture_staging import CaptureStaging
from .capture_coordination import CaptureCoordination


class _CaptureFsidUnavailable(ProtocolError):
    """A live path can be checked, but no durable volume proof is available."""


def _capture_path_identity(path, *, directory=False, allow_missing=False, persistent=True):
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if allow_missing:
                return None
            raise
        is_directory = part != path or directory
        if (stat.S_ISLNK(info.st_mode) or
                (is_directory and not stat.S_ISDIR(info.st_mode)) or
                (not is_directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
            raise ProtocolError("CAPTURE_RETAINED_PATH_UNSAFE")
    if not persistent:
        return [info.st_dev, info.st_ino]
    try:
        fsid = os.statvfs(path).f_fsid
    except (AttributeError, NotImplementedError) as exc:
        raise _CaptureFsidUnavailable("CAPTURE_RETAINED_FSID_UNAVAILABLE") from exc
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP):
            raise
        raise _CaptureFsidUnavailable("CAPTURE_RETAINED_FSID_UNAVAILABLE") from exc
    if type(fsid) is not int or fsid == 0:
        raise _CaptureFsidUnavailable("CAPTURE_RETAINED_FSID_UNAVAILABLE")
    return {"fsid": fsid, "inode": info.st_ino}


def _capture_private_paths(root):
    # Transport-created directories may be 0755; producer databases are private.
    for path, forbidden in ((root, 0o022), (root / "capture.sqlite3", 0o077)):
        info = path.lstat()
        if info.st_uid != os.getuid() or info.st_mode & forbidden:
            raise ProtocolError("CAPTURE_RETAINED_PERMISSIONS_UNSAFE")


def _expire_capture_replicas(store, open_db, clock):
    """Body-only cleanup shared by live producers and registered local owners."""
    with store._tx_lock:
        for table, field in (("capture_message", "event"), ("capture_rejected", "snapshot")):
            after = 0
            while True:
                with open_db() as db:
                    rows = db.execute(f"SELECT rowid AS cleanup_rowid,* FROM {table} WHERE rowid>? "
                        f"AND json_extract({field},'$.expired') IS NOT 1 ORDER BY rowid LIMIT 200",
                        (after,)).fetchall()
                    for row in rows:
                        now_ms = int(clock() * 1000)
                        value = json.loads(row[field] or "{}")
                        occurred_at = value.get("occurred_at")
                        expired = store.capture_source_expired(row["source_seq"], now_ms=now_ms,
                            source_ts_ms=int(occurred_at * 1000) if occurred_at is not None else None)
                        if not expired:
                            continue  # Missing source proof is not an expiry decision.
                        db.execute(f"UPDATE {table} SET {field}=? WHERE rowid=?",
                                   ('{"expired":true}', row["cleanup_rowid"]))
                        if table == "capture_message":
                            db.execute("UPDATE capture_outbox SET payload='{}' WHERE capture_id=?", (row["id"],))
                        else:
                            db.execute("UPDATE capture_rejected SET state='expired' WHERE source_seq=?", (row["source_seq"],))
                if len(rows) < 200:
                    break
                after = rows[-1]["cleanup_rowid"]


class WechatCaptureProducer(CaptureStaging):
    """Consume the durable native outbox without executing or classifying sends."""
    def __init__(self, *, store, grant, adapter, root, media_provider=None,
                 clock=time.time, online_guard=lambda: True, refresher=None,
                 authorized_guard=lambda: True):
        self.store, self.grant, self.adapter = store, grant, adapter
        self.media_provider, self.clock = media_provider, clock
        self.online_guard, self.refresher = online_guard, refresher
        self.authorized_guard = authorized_guard
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root/"capture.sqlite3"
        self.lock = threading.RLock()
        self.retention_cleanup_enabled = True
        self.transport_retention_owner = None
        self.nonce = uuid.uuid4().hex
        self.ready_until = 0.0
        self.active_native_ids = frozenset()
        self.last_hello = float("-inf")
        self.error = None
        self.adapter.manifest_handler = self.accept_manifest
        # CaptureTransport consults this for both initial writes and retries.
        self.adapter.delivery_guard = self.delivery_permitted
        bounds = store.capture_source_bounds()
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS capture_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS capture_message(
                    id TEXT PRIMARY KEY,message_id TEXT NOT NULL,native_id TEXT NOT NULL,ext_msg_id TEXT NOT NULL,
                    source_seq INTEGER NOT NULL,historical INTEGER NOT NULL,content_revision INTEGER NOT NULL,
                    media_revision INTEGER NOT NULL,content_hash TEXT NOT NULL,media_hash TEXT NOT NULL,
                    event TEXT NOT NULL,checked_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS capture_outbox(id TEXT PRIMARY KEY,capture_id TEXT NOT NULL,payload TEXT NOT NULL,
                    published INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS capture_backfill(native_id TEXT,ext_msg_id TEXT,state TEXT NOT NULL,error TEXT,
                    PRIMARY KEY(native_id,ext_msg_id));
                CREATE TABLE IF NOT EXISTS capture_rejected(source_seq INTEGER PRIMARY KEY,code TEXT NOT NULL,
                    message_id TEXT,native_id TEXT,ext_msg_id TEXT,snapshot TEXT,state TEXT NOT NULL DEFAULT 'pending',
                    checked_at REAL NOT NULL DEFAULT 0,recovered_seq INTEGER);
            """)
            rejected_columns = {row[1] for row in db.execute("PRAGMA table_info(capture_rejected)")}
            for name, declaration in (("message_id", "TEXT"), ("native_id", "TEXT"), ("ext_msg_id", "TEXT"),
                                      ("snapshot", "TEXT"), ("state", "TEXT NOT NULL DEFAULT 'pending'"),
                                      ("checked_at", "REAL NOT NULL DEFAULT 0"), ("recovered_seq", "INTEGER")):
                if name not in rejected_columns:
                    db.execute("ALTER TABLE capture_rejected ADD COLUMN " + name + " " + declaration)
            old = db.execute("SELECT value FROM capture_meta WHERE key='grant'").fetchone()
            if old and old[0] != grant.grant_id:
                raise ProtocolError("CAPTURE_STATE_SCOPE_CHANGED")
            source_kind = db.execute("SELECT value FROM capture_meta WHERE key='source_kind'").fetchone()
            if old and (not source_kind or source_kind[0] != "native-capture-source-v1"):
                raise ProtocolError("CAPTURE_SOURCE_NAMESPACE_CHANGED")
            db.execute("INSERT OR IGNORE INTO capture_meta VALUES('grant',?)", (grant.grant_id,))
            db.execute("INSERT OR IGNORE INTO capture_meta VALUES('source_kind','native-capture-source-v1')")
            db.execute("INSERT OR IGNORE INTO capture_meta VALUES('cursor',?)", (str(bounds[1] or 0),))
        self.path.chmod(0o600)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=FULL")
        with closing(connection), connection:
            yield connection

    def _account(self):
        matches = [row for row in self.store.list_accounts(channel="wechat")
                   if str(row.get("self_uid") or "") == self.grant.account_uid
                   and row.get("enabled", True) and not row.get("deleted_ms")
                   and row.get("state") in ("running", "degraded")]
        return matches[0] if len(matches) == 1 else None

    def _expired(self, source_seq, occurred_at=None):
        now_ms = int(self.clock() * 1000)
        return self.store.capture_source_expired(source_seq, now_ms=now_ms,
            source_ts_ms=int(occurred_at * 1000) if occurred_at is not None else None) is not False

    def expire_replicas(self):
        """Scrub owned bodies even without a live account or publication grant."""
        with self.lock:
            if self.retention_cleanup_enabled:
                _expire_capture_replicas(self.store, self.db, self.clock)

    def accept_manifest(self, envelope):
        from server.file_gateway_transport import require_collector_ready
        require_collector_ready(self.authorized_guard)
        payload = envelope.get("payload") if isinstance(envelope, dict) else None
        validate_payload(payload, self.grant)
        if payload["op"] != "capture_ready":
            raise ProtocolError("CAPTURE_PRODUCER_INPUT_INVALID")
        if payload["nonce"] != self.nonce:
            return  # A delayed response cannot extend a newer handshake.
        now = self.clock()
        if not 0 < payload["lease_until"] - now <= LEASE_SECONDS:
            raise ProtocolError("CAPTURE_LEASE_INVALID")
        self.ready_until = payload["lease_until"]
        self.active_native_ids = frozenset(payload["active_native_ids"])

    def delivery_permitted(self, envelope):
        if self.authorized_guard() is not True:
            return False
        payload = envelope.get("payload", {})
        if payload.get("op") == "data_ack":
            return True
        try:
            validate_payload(payload, self.grant)
        except (ProtocolError, TypeError, ValueError):
            return False
        if payload["op"] == "capture_hello":
            return True
        if not self.clock() < self.ready_until or self.online_guard() is not True or self._account() is None:
            return False
        event = payload.get("event")
        if event:
            return (not self._expired(event["source_seq"], event["occurred_at"]) and
                    event["session"]["native_id"] in self.active_native_ids)
        with self.db() as db:
            row = db.execute("SELECT native_id,source_seq,event FROM capture_message WHERE id=?", (payload.get("capture_id"),)).fetchone()
        if not row:
            return False
        event = json.loads(row["event"])
        return (not event.get("expired") and not self._expired(row["source_seq"], event.get("occurred_at"))
                and row["native_id"] in self.active_native_ids)

    def request_backfill(self, native_id, ext_msg_id):
        if (native_id not in self.grant.selected_native_ids or not isinstance(ext_msg_id, str)
                or not ext_msg_id or len(ext_msg_id) > 512 or not ext_msg_id.isprintable()):
            raise ProtocolError("CAPTURE_BACKFILL_SCOPE_INVALID")
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO capture_backfill VALUES(?,?,'pending',NULL)", (native_id, ext_msg_id))

    def _refresh(self):
        with self.db() as db:
            rows = db.execute(
                "SELECT id,message_id,source_seq,historical,content_hash,media_hash FROM capture_message "
                "WHERE json_extract(event,'$.expired') IS NOT 1 "
                "ORDER BY (json_extract(event,'$.media_state')='pending') DESC, checked_at, rowid LIMIT 20"
            ).fetchall()
        touched = []
        for row in rows:
            try:
                cid, event, blobs = self._snapshot(row["message_id"], row["source_seq"], bool(row["historical"]))
                content_hash = digest({key: event[key] for key in ("kind", "type", "direction", "text", "is_recalled")})
                media_hash = digest({key: event[key] for key in ("media_state", "media", "attachments")})
                if cid == row["id"] and content_hash == row["content_hash"] and media_hash == row["media_hash"]:
                    touched.append((self.clock(), row["id"]))
                    continue
                self._stage(row["message_id"], row["source_seq"], bool(row["historical"]))
            except (ProtocolError, OSError, ValueError) as exc:
                self.error = str(exc) if isinstance(exc, ProtocolError) else type(exc).__name__
                touched.append((self.clock(), row["id"]))
        if touched:
            with self.db() as db:
                db.executemany("UPDATE capture_message SET checked_at=? WHERE id=?", touched)

    def tick(self):
        with self.lock:
            self.expire_replicas()
            if self.authorized_guard() is not True:
                self.ready_until = 0
                self.active_native_ids = frozenset()
                return
            self.error = None
            if self.clock() - self.last_hello >= 20:
                self.nonce = uuid.uuid4().hex
                payload = make_payload(self.grant, "capture_hello", nonce=self.nonce)
                self.adapter.publish_manifest(payload, message_id="capture-"+digest(payload))
                self.last_hello = self.clock()
            if self.adapter.poll(limit=4):
                raise ProtocolError("CAPTURE_NON_MANIFEST_REJECTED")
            if self.online_guard() is not True or self._account() is None:
                return
            self._scan()
            self._retry_rejected()
            self._backfill()
            self._refresh()
            if not self.clock() < self.ready_until or not self.active_native_ids:
                return
            with self.db() as db:
                placeholders = ",".join("?" for _ in self.active_native_ids)
                rows = db.execute("SELECT o.id,o.payload FROM capture_outbox o JOIN capture_message m ON m.id=o.capture_id "
                    "WHERE o.published=0 AND json_extract(m.event,'$.expired') IS NOT 1 "
                    "AND m.native_id IN ("+placeholders+") ORDER BY o.rowid LIMIT 16",
                    tuple(self.active_native_ids)).fetchall()
            sent = 0
            for row in rows:
                payload = json.loads(row["payload"])
                if not self.delivery_permitted({"payload": payload}):
                    continue
                if self.transport_retention_owner is not None:
                    with self.store._tx_lock, self.db() as db:
                        event = payload.get("event")
                        if event is None:
                            fact = db.execute("SELECT event FROM capture_message WHERE id=?",
                                              (payload["capture_id"],)).fetchone()
                            event = json.loads(fact[0])
                        self.transport_retention_owner.record_packet(db, row["id"], event, int(self.clock() * 1000))
                try:
                    self.adapter.publish_manifest(payload, message_id=row["id"])
                except WechatUplinkPaused:
                    break
                with self.db() as db:
                    db.execute("UPDATE capture_outbox SET published=1 WHERE id=?", (row["id"],))
                sent += 1
                if sent >= 16:
                    break

    def status(self):
        with self.db() as db:
            pending = db.execute("SELECT COUNT(*) FROM capture_outbox WHERE published=0").fetchone()[0]
            facts = db.execute("SELECT COUNT(*) FROM capture_message").fetchone()[0]
            rejected = db.execute("SELECT COUNT(*) FROM capture_rejected").fetchone()[0]
        return {"grant_id": self.grant.grant_id, "ready": self.clock() < self.ready_until,
                "lease_until": self.ready_until, "pending_packets": pending, "facts": facts,
                "rejected_sources": rejected, "error": self.error}


class WechatCaptureCoordinator(CaptureCoordination):
    """Load explicit local authorizations and share only the existing file client."""
    _OWNER_PREFIX = "capture.retained_owner."

    def __init__(self, host, *, grant_path=None, refresher=None):
        self.host = host
        self._host_lease = getattr(host, "_lease", None)
        self.grant_path = grant_path if grant_path is not None else os.environ.get("QTRADE_WECHAT_CAPTURE_GRANTS", "")
        self.refresher = refresher
        self.producers = {}
        self._live_owners = {}  # Never persisted or used for retired cleanup.
        self.error = None
        self._retained_cleanup_errors = {}
