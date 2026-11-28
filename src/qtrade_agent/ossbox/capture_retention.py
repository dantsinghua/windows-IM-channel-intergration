"""Local capture manifest deadlines and exact, credential-free transport ownership."""
from __future__ import annotations
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3

from relay.protocol import ProtocolError, digest
from server.transports import register_retained_deadlines, scrub_retained_replicas

from ..retention import DAY_MS, effective_message_days, retention_upper_cap, shared_deadline_seconds
from .capture import _capture_path_identity, _capture_private_paths
from .retention import _INSERT_OWNER, _cleanup_owners, _owner_registration, _retention_page

PREFIX = "capture.retained_transport."


def probe_publication(root):
    path = root / "publication.sqlite3"
    identity = _capture_path_identity(path, persistent=False)
    info = path.lstat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProtocolError("CAPTURE_RETAINED_PERMISSIONS_UNSAFE")
    return identity


class CaptureTransportOwner:
    def __init__(self, store, data_dir, record, *, cleanup_cap=None):
        self.store, self.record, self.cleanup_cap = store, record, cleanup_cap
        self.data_dir = Path(os.path.abspath(data_dir))
        self.root = self.data_dir / record["relative_root"]
        self.path = self.root / "publication.sqlite3"

    def validate(self):
        r, c = self.record, self.record["capture_owner"]
        relative = Path(r["relative_root"])
        if (r["version"] != 1 or c["version"] != 2 or relative.is_absolute()
                or ".." in relative.parts or relative.as_posix() != r["relative_root"]
                or tuple(relative.parts[-2:]) != ("wechat-capture", c["grant_id"])
                or c["source_kind"] != "native-capture-source-v1"
                or c["relative_root"] != "wechat-capture/" + c["grant_id"]
                or self.store.settings_get("capture.retained_owner." + c["grant_id"]) != c):
            raise ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
        expected = dict(owner="qtrade-local", scope="xunjia:" + digest([
            c["owner_user_id"], c["workbench_id"], c["native_uid"], "wechat"]),
            owner_user_id=c["owner_user_id"], workbench_id=c["workbench_id"],
            account_uid=c["native_uid"], channel="wechat")
        if r["owner_scope"] != expected:
            raise ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
        if (_capture_path_identity(self.root, directory=True) != c["root_identity"]
                or _capture_path_identity(self.root / "capture.sqlite3") != c["db_identity"]
                or _capture_path_identity(self.path) != r["publication_identity"]):
            raise ProtocolError("CAPTURE_RETAINED_FILE_CHANGED")
        _capture_private_paths(self.root)
        probe_publication(self.root)

    @contextmanager
    def db(self):
        self.validate()
        db = sqlite3.connect((self.root / "capture.sqlite3").as_uri() + "?mode=rw", uri=True, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                c = self.record["capture_owner"]
                meta = dict(db.execute("SELECT key,value FROM capture_meta WHERE key IN ('grant','source_kind')"))
                if meta != {"grant": c["grant_id"], "source_kind": c["source_kind"]}:
                    raise ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
                yield db
                self.validate()
        finally:
            db.close()

    def prepare(self):
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS capture_transport_source(
                source TEXT PRIMARY KEY,source_seq INTEGER NOT NULL,source_ts_ms INTEGER NOT NULL,
                account_id TEXT NOT NULL,session_id TEXT NOT NULL,identity_epoch INTEGER NOT NULL,
                deadline_ms INTEGER NOT NULL,retired INTEGER NOT NULL DEFAULT 0)""")

    def deadline(self, row, now_ms):
        session = self.store.con.execute("""SELECT retention_days FROM sessions
            WHERE id=? AND account_id=? AND identity_epoch=?""",
            (row["session_id"], row["account_id"], row["identity_epoch"])).fetchone()
        account = self.store.get_account(row["account_id"])
        days = effective_message_days(self.store.capture_retention_days,
            account["retention_days"] if account else None, session[0] if session else None,
            retention_upper_cap(self.store.retention_critical_cap, self.cleanup_cap))
        deadline = min(row["deadline_ms"], row["source_ts_ms"] + days * DAY_MS)
        expired = self.store.capture_source_expired(row["source_seq"], now_ms=now_ms,
                                                   source_ts_ms=row["source_ts_ms"])
        if expired is True or row["retired"]:
            deadline = min(deadline, now_ms - 1)
        return deadline

    def register(self, deadlines, now_ms):
        self.validate()
        register_retained_deadlines(path=self.path, owner_scope=self.record["owner_scope"],
            file_identity=self.record["publication_identity"],
            source_deadlines={key: shared_deadline_seconds(value) for key, value in deadlines.items()},
            now=now_ms / 1000)

    def _update_deadline(self, db, row, now_ms, source=None):
        deadline = self.deadline(row, now_ms)
        db.execute("UPDATE capture_transport_source SET deadline_ms=?,retired=MAX(retired,?) WHERE source=?",
                   (deadline, int(deadline < now_ms), row["source"] if source is None else source))
        return deadline

    def record_packet(self, db, message_id, event, now_ms):
        """Called before outbox/body writes, while the producer owns the source lock."""
        self.validate()
        native = self.store.con.execute("SELECT * FROM native_capture_source WHERE seq=?",
                                        (event["source_seq"],)).fetchone()
        c = self.record["capture_owner"]
        if (native is None or native["native_uid"] != c["native_uid"]
                or native["identity_epoch"] != event["identity_epoch"]
                or native["ext_msg_id"] != event["ext_msg_id"]):
            raise ProtocolError("CAPTURE_RETAINED_SOURCE_UNVERIFIED")
        payload = json.loads(native["payload_json"])
        if payload.get("expired"):
            raise ProtocolError("CAPTURE_SOURCE_EXPIRED")
        session_id = payload["session_id"]
        if session_id != native["account_id"] + ":" + event["session"]["native_id"]:
            raise ProtocolError("CAPTURE_RETAINED_SOURCE_UNVERIFIED")
        stamp = min(payload["ts_ms"], round(event["occurred_at"] * 1000))
        source = "manifest:" + message_id
        db.execute("""INSERT OR IGNORE INTO capture_transport_source VALUES(?,?,?,?,?,?,?,0)""",
            (source, native["seq"], stamp, native["account_id"], session_id,
             native["identity_epoch"], stamp + 30 * DAY_MS))
        row = db.execute("SELECT * FROM capture_transport_source WHERE source=?", (source,)).fetchone()
        deadline = self._update_deadline(db, row, now_ms, source)
        self.register({source: deadline}, now_ms)
        if row["retired"] or deadline < now_ms:
            raise ProtocolError("CAPTURE_SOURCE_EXPIRED")

    def cleanup(self, now_ms, limit):
        # Only bounded local metadata is held with Store; shared body locks are
        # acquired after releasing both Store and capture SQLite transactions.
        with self.store._tx_lock:
            with self.db() as db:
                _, rows = _retention_page(db,
                    "SELECT value FROM capture_meta WHERE key='transport_retention_cursor'",
                    "SELECT rowid AS position,* FROM capture_transport_source", lambda: min(limit, 200))
                deadlines = {}
                for row in rows:
                    deadlines[row["source"]] = self._update_deadline(db, row, now_ms)
            self.register(deadlines, now_ms)
            if rows:
                with self.db() as db:
                    db.execute("""INSERT INTO capture_meta VALUES('transport_retention_cursor',?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(rows[-1]["position"]),))
        self.validate()
        return scrub_retained_replicas(path=self.path, owner_scope=self.record["owner_scope"],
            file_identity=self.record["publication_identity"], source_deadlines={},
            now=now_ms / 1000, limit=limit)


def load_capture_transport(store, data_dir, grant_id, *, cleanup_cap=None):
    record = store.settings_get(PREFIX + grant_id)
    if record is None:
        return None
    if record["capture_owner"]["grant_id"] != grant_id:
        raise ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
    owner = CaptureTransportOwner(store, data_dir, record, cleanup_cap=cleanup_cap)
    owner.validate()
    return owner


def register_capture_transport(store, data_dir, root, capture_owner, adapter, now_ms):
    root = Path(os.path.abspath(root))
    relative = root.relative_to(Path(os.path.abspath(data_dir))).as_posix()
    record = dict(version=1, relative_root=relative, capture_owner=capture_owner,
        publication_identity=_capture_path_identity(root / "publication.sqlite3"),
        owner_scope=dict(owner="qtrade-local", scope=adapter.store.scope,
            owner_user_id=capture_owner["owner_user_id"], workbench_id=capture_owner["workbench_id"],
            account_uid=capture_owner["native_uid"], channel="wechat"))
    owner = CaptureTransportOwner(store, data_dir, record)
    owner.validate()
    key = PREFIX + capture_owner["grant_id"]
    with _owner_registration(store, key) as (db, old):
        if old is not None and json.loads(old[0]) != record:
            raise ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
        db.execute(_INSERT_OWNER,
                   (key, json.dumps(record), now_ms, "system:capture-transport"))
    owner.prepare()
    adapter.store.scrub_replica_bodies(owner_scope=record["owner_scope"],
        source_deadlines={}, now=now_ms / 1000, limit=1)
    return owner


def cleanup_capture_transports(store, data_dir, *, now_ms, limit, cleanup_cap=None):
    def resolve(entry):
        grant_id = entry["value"]["capture_owner"]["grant_id"]
        if entry["key"] != PREFIX + grant_id:
            raise ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
        return load_capture_transport(store, data_dir, grant_id, cleanup_cap=cleanup_cap)

    return _cleanup_owners(store.settings_list_prefix(PREFIX), now_ms, limit, resolve, lambda: sqlite3.Error)
