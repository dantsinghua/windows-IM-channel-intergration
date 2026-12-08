"""Durable selection of an account on one institutional workbench."""
import hashlib
import json
import logging
import os
import re
import stat
import uuid
from contextlib import ExitStack, contextmanager

log = logging.getLogger(__name__)


class ClaimLivenessMixin:
    """Track fresh downlink polls and non-expired holder envelopes before manifest dispatch."""

    @contextmanager
    def _control_poll_scope(self):
        previous = getattr(self, "_tracking_control_poll", False)
        self._tracking_control_poll = True
        try:
            yield
        finally:
            self._tracking_control_poll = previous

    def _receive_one(self):
        try:
            value = super()._receive_one()
        except Exception:
            self.last_control_poll_ok = False
            raise
        if getattr(self, "_tracking_control_poll", False):
            drained = value is None
            if not drained:
                pending_fn = getattr(self.inbound, "pending", None)
                try:
                    drained = callable(pending_fn) and pending_fn() == 0
                except Exception:
                    drained = False
            if drained:
                self.last_control_poll_ok = True
                self.last_control_poll_at = self.clock()
        return value

    def _has_unacked_items(self, payload):
        from relay.protocol import ProtocolError, token

        items = payload.get("items")
        if not isinstance(items, list) or not (0 < len(items) <= 100):
            return False
        pairs = []
        for item in items:
            if not isinstance(item, dict):
                return False
            try:
                mid = token(item.get("id"))
            except ProtocolError:
                return False
            fp = item.get("fingerprint")
            if not isinstance(fp, str) or not re.fullmatch(r"[a-f0-9]{64}", fp):
                return False
            pairs.append((mid, fp))
        with self.store.db() as db:
            return any(
                db.execute(
                    "SELECT 1 FROM ip_delivery WHERE scope=? AND id=? AND fingerprint=? AND acked=0",
                    (self.store.scope, mid, fp),
                ).fetchone()
                for mid, fp in pairs
            )

    def _stage_downloads(self):
        with self.store.db() as db:
            stored = db.execute(
                "SELECT seq, blob, received_at FROM fg_download WHERE scope=? AND state='STORED' ORDER BY seq",
                (self.store.scope,),
            ).fetchall()
        super()._stage_downloads()
        if not stored:
            return
        seqs = [r["seq"] for r in stored]
        placeholders = ",".join("?" * len(seqs))
        with self.store.db() as db:
            staged_seqs = {
                r[0]
                for r in db.execute(
                    f"SELECT seq FROM fg_download WHERE scope=? AND state='STAGED' AND seq IN ({placeholders})",
                    (self.store.scope, *seqs),
                )
            }
        if not staged_seqs:
            return
        from relay.gateway_paths import CONTRACT
        from relay.protocol import EnvelopeNotReady, EnvelopeRejected, ProtocolError

        now = self.clock()
        ctx_obs = getattr(self, "context_observer", None)
        con_obs = getattr(self, "consumer_observer", None)
        ack_obs = getattr(self, "ack_observer", None)
        for row in stored:
            if row["seq"] not in staged_seqs or not row["blob"]:
                continue
            try:
                if self.store.blob_expired(row["blob"]):
                    continue
                # unpack() without allow_expired rejects expired commands entering EXPIRED_SETTLEMENT.
                env = self.codec.unpack(bytes(row["blob"]))
            except (EnvelopeRejected, EnvelopeNotReady, ProtocolError, ValueError):
                continue
            received_at = row["received_at"]
            stamp = min(now, received_at) if isinstance(received_at, (int, float)) else now
            kind = env.get("kind")
            payload = env.get("payload")
            if not isinstance(payload, dict):
                continue
            if kind in ("command", "query", "cancel", "session_reset"):
                ctx = payload.get("context_id")
                if callable(ctx_obs) and isinstance(ctx, str) and ctx:
                    ctx_obs(ctx, stamp)
            elif kind == "manifest" and payload.get("contract") == CONTRACT:
                op = payload.get("op")
                if op == "activate_context":
                    ctx = payload.get("context_id")
                    if callable(ctx_obs) and isinstance(ctx, str) and ctx:
                        ctx_obs(ctx, stamp)
                elif op in ("sync_account_claims", "claim_account"):
                    cid, hid = payload.get("consumer_id"), payload.get("holder_id")
                    if (callable(con_obs) and isinstance(cid, str) and cid
                            and isinstance(hid, str) and hid and hid.isprintable()
                            and len(hid) <= 160 and hid == hid.strip()):
                        con_obs(cid, hid, stamp)
                elif op == "data_ack" and callable(ack_obs) and self._has_unacked_items(payload):
                    ack_obs(stamp)

    def _accept_ack(self, payload):
        fresh = self._has_unacked_items(payload)
        super()._accept_ack(payload)
        observer = getattr(self, "ack_observer", None)
        if fresh and callable(observer):
            observer(self.clock())


class AccountClaims:
    def __init__(self, publisher):
        self.publisher = publisher
        self.boot_at = publisher.clock()
        with publisher.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS account_claim(
                channel TEXT NOT NULL, uid TEXT NOT NULL, consumer_id TEXT UNIQUE,
                holder_id TEXT, generation INTEGER NOT NULL, context_id TEXT,
                context_version INTEGER, release_fingerprint TEXT,
                claimed_at REAL, last_seen_at REAL, renewal_challenge TEXT,
                probe_id TEXT, probe_at REAL, PRIMARY KEY(channel,uid))""")
            columns = {r[1] for r in db.execute("PRAGMA table_info(account_claim)")}
            for col, ddl in (
                ("claimed_at", "REAL"),
                ("last_seen_at", "REAL"),
                ("renewal_challenge", "TEXT"),
                ("probe_id", "TEXT"),
                ("probe_at", "REAL"),
            ):
                if col not in columns:
                    db.execute(f"ALTER TABLE account_claim ADD COLUMN {col} {ddl}")
            db.execute(
                "UPDATE account_claim SET claimed_at=COALESCE(claimed_at,?), "
                "last_seen_at=COALESCE(last_seen_at,?), probe_id=NULL, probe_at=NULL "
                "WHERE consumer_id IS NOT NULL AND (claimed_at IS NULL OR last_seen_at IS NULL OR probe_at IS NOT NULL)",
                (self.boot_at, self.boot_at),
            )
            db.execute("""CREATE TABLE IF NOT EXISTS account_claim_retired(
                channel TEXT,uid TEXT,context_id TEXT,PRIMARY KEY(channel,uid,context_id))""")

    @staticmethod
    def current_context(ledger):
        with ledger._db() as db:
            row = db.execute("SELECT context_id,version FROM rx_context WHERE scope=?", (ledger.scope,)).fetchone()
        return tuple(row) if row else None

    @staticmethod
    def validate(p, now, *, release=False):
        from relay.protocol import token
        from server.receiver_ledger import ContextShapeError
        try:
            for key in ("request_id", "consumer_id"):
                token(p.get(key))
            holder = p.get("holder_id")
            if not isinstance(holder, str) or not holder or not holder.isprintable() or len(holder) > 160 or holder != holder.strip():
                raise ValueError
            if type(p.get("expected_generation")) is not int or p["expected_generation"] < 0:
                raise ValueError
            token(p.get("context_id"))
            if not release:
                if type(p.get("context_version")) is not int or not 0 < p["context_version"] <= int((now + 60) * 1_000_000):
                    raise ValueError
                if not isinstance(p.get("renewal_challenge"), str) or not re.fullmatch("[0-9a-f]{32}", p["renewal_challenge"]):
                    raise ValueError
        except (ValueError, TypeError):
            raise ContextShapeError("ACCOUNT_CLAIM_REQUEST_INVALID") from None

    def _adoption_matches(self, channel, uid, p, physical):
        path = self.publisher.root / "account-claim-adoptions.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            enforce_mode = os.name != "nt" and not os.path.abspath(path).startswith("/mnt/")
            if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                    or (enforce_mode and (info.st_mode & 0o022)) or info.st_size > 65536):
                return False
            data = json.loads(stream.read(65537))
        digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
        wanted = {"institution_id": self.publisher.keys.institution_id, "workbench_id": self.publisher.workbench,
                  "channel": channel, "account_uid": uid, "consumer_id": p["consumer_id"], "holder_id": p["holder_id"],
                  "previous_context_sha256": digest(p["context_id"]), "previous_version": p["context_version"],
                  "physical_context_sha256": digest(physical[0]), "physical_version": physical[1]}
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("adoptions"), list):
            return False
        # Before first enrolment the reviewed site may not yet have a generated consumer ID.
        # Its original context and the active receiver context must still both match.
        unassigned = {k: v for k, v in wanted.items() if k != "consumer_id"}
        return any(entry == wanted or entry == unassigned for entry in data["adoptions"])

    def rows(self):
        with self.publisher.db() as db:
            return {(r["channel"], r["uid"]): r for r in db.execute("SELECT * FROM account_claim")}

    @staticmethod
    def public(row, physical=None):
        if row and row["consumer_id"] is not None:
            return {"state": "occupied", "consumer_id": row["consumer_id"], "holder_id": row["holder_id"],
                    "generation": row["generation"]}
        if row is None and physical:
            return {"state": "legacy", "generation": 0, "context_sha256": hashlib.sha256(physical[0].encode()).hexdigest()}
        return {"state": "free", "generation": row["generation"] if row else 0}

    def permits(self, channel, uid, context):
        with self.publisher.db() as db:
            row = db.execute("SELECT consumer_id,context_id FROM account_claim WHERE channel=? AND uid=?",
                             (channel, uid)).fetchone()
        return row is None or (row["consumer_id"] is not None and row["context_id"] == context)

    @staticmethod
    def _drained(locks, ledger, quiescent):
        from server.receiver_ledger import account_lock
        try:
            locks.enter_context(account_lock(ledger.path, ledger.binding, blocking=False))
        except BlockingIOError:
            return False
        return callable(quiescent) and quiescent() is True

    def touch_consumer(self, consumer_id, holder_id, *, now=None):
        stamp = self.publisher.clock() if now is None else now
        with self.publisher.db() as db:
            db.execute(
                "UPDATE account_claim "
                "SET last_seen_at = CASE WHEN last_seen_at IS NULL OR last_seen_at < ? THEN ? ELSE last_seen_at END, "
                "    probe_id = CASE WHEN probe_at IS NULL OR ? >= probe_at THEN NULL ELSE probe_id END, "
                "    probe_at = CASE WHEN probe_at IS NULL OR ? >= probe_at THEN NULL ELSE probe_at END "
                "WHERE consumer_id=? AND holder_id=? "
                "AND (last_seen_at IS NULL OR last_seen_at < ? OR (probe_at IS NOT NULL AND ? >= probe_at))",
                (stamp, stamp, stamp, stamp, consumer_id, holder_id, stamp, stamp),
            )

    def touch_context(self, channel, uid, context_id, *, now=None):
        if not isinstance(context_id, str) or not context_id:
            return
        stamp = self.publisher.clock() if now is None else now
        with self.publisher.db() as db:
            db.execute(
                "UPDATE account_claim "
                "SET last_seen_at = CASE WHEN last_seen_at IS NULL OR last_seen_at < ? THEN ? ELSE last_seen_at END, "
                "    probe_id = CASE WHEN probe_at IS NULL OR ? >= probe_at THEN NULL ELSE probe_id END, "
                "    probe_at = CASE WHEN probe_at IS NULL OR ? >= probe_at THEN NULL ELSE probe_at END "
                "WHERE channel=? AND uid=? AND consumer_id IS NOT NULL AND context_id=? "
                "AND (last_seen_at IS NULL OR last_seen_at < ? OR (probe_at IS NOT NULL AND ? >= probe_at))",
                (stamp, stamp, stamp, stamp, channel, uid, context_id, stamp, stamp),
            )

    def touch_delivery_ack(self, channel, uid, *, now=None):
        stamp = self.publisher.clock() if now is None else now
        with self.publisher.db() as db:
            db.execute(
                "UPDATE account_claim "
                "SET last_seen_at = CASE WHEN last_seen_at IS NULL OR last_seen_at < ? THEN ? ELSE last_seen_at END, "
                "    probe_id = CASE WHEN probe_at IS NULL OR ? >= probe_at THEN NULL ELSE probe_id END, "
                "    probe_at = CASE WHEN probe_at IS NULL OR ? >= probe_at THEN NULL ELSE probe_at END "
                "WHERE channel=? AND uid=? AND consumer_id IS NOT NULL "
                "AND (last_seen_at IS NULL OR last_seen_at < ? OR (probe_at IS NOT NULL AND ? >= probe_at))",
                (stamp, stamp, stamp, stamp, channel, uid, stamp, stamp),
            )

    def activate(self, channel, uid, ledger, context, version, highwater):
        from relay.protocol import ProtocolError
        with self.publisher.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT consumer_id,context_id,context_version FROM account_claim WHERE channel=? AND uid=?",
                             (channel, uid)).fetchone()
            if row and (row["consumer_id"] is None or row["context_id"] != context
                        or type(version) is not int or version < row["context_version"]):
                raise ProtocolError("CONTEXT_SUPERSEDED")
            state = ledger.activate_context(context, version, published_source_highwater=highwater)
            if row:
                now = self.publisher.clock()
                new_version = max(version, row["context_version"])
                db.execute(
                    "UPDATE account_claim SET context_version=?, last_seen_at=?, probe_id=NULL, probe_at=NULL "
                    "WHERE channel=? AND uid=?",
                    (new_version, now, channel, uid),
                )
            return state

    def decide(self, channel, uid, p, ledger, *, release=False, quiescent=None):
        from relay.protocol import digest
        result = {k: p[k] for k in ("request_id", "consumer_id", "holder_id")}
        with ExitStack() as locks, self.publisher.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM account_claim WHERE channel=? AND uid=?", (channel, uid)).fetchone()
            gen = row["generation"] if row else 0
            same = row and (row["consumer_id"], row["holder_id"]) == (p["consumer_id"], p["holder_id"])
            def conflict(reason):
                return {**result, "status": "conflict", "generation": gen, "reason": reason}
            if release:
                fingerprint = digest([result, p["expected_generation"], p["context_id"]])
                if row and row["consumer_id"] is None and row["release_fingerprint"] == fingerprint:
                    return {**result, "status": "released", "generation": gen}
                if not same or p["expected_generation"] != gen or p["context_id"] != row["context_id"]:
                    return conflict("ACCOUNT_CLAIM_CHANGED")
                if not self._drained(locks, ledger, quiescent):
                    return conflict("ACCOUNT_CLAIM_BUSY")
                db.execute("INSERT OR IGNORE INTO account_claim_retired VALUES(?,?,?)", (channel, uid, row["context_id"]))
                db.execute("""UPDATE account_claim SET consumer_id=NULL,holder_id=NULL,generation=generation+1,
                              context_id=NULL,context_version=NULL,release_fingerprint=?,
                              claimed_at=NULL,last_seen_at=NULL,renewal_challenge=NULL,probe_id=NULL,probe_at=NULL
                              WHERE channel=? AND uid=?""",
                           (fingerprint, channel, uid))
                return {**result, "status": "released", "generation": gen + 1}
            now = self.publisher.clock()
            if same:
                if p["context_id"] != row["context_id"] or p["expected_generation"] not in (gen, gen - 1):
                    return conflict("ACCOUNT_CLAIM_CONTEXT_CHANGED")
                context, version = row["context_id"], row["context_version"]
                physical = self.current_context(ledger)
                if physical and physical[0] == context:
                    version = max(version, physical[1])
                db.execute(
                    "UPDATE account_claim SET context_version=?, last_seen_at=?, renewal_challenge=?, "
                    "probe_id=NULL, probe_at=NULL WHERE channel=? AND uid=?",
                    (version, now, p["renewal_challenge"], channel, uid),
                )
            else:
                if row and row["consumer_id"] is not None:
                    return conflict("ACCOUNT_OCCUPIED")
                if p["expected_generation"] != gen:
                    return conflict("ACCOUNT_CLAIM_CHANGED")
                if db.execute("SELECT 1 FROM account_claim WHERE consumer_id=?", (p["consumer_id"],)).fetchone():
                    return conflict("CONSUMER_ALREADY_BOUND")
                context, version = p["context_id"], p["context_version"]
                if db.execute("SELECT 1 FROM account_claim_retired WHERE channel=? AND uid=? AND context_id=?",
                              (channel, uid, context)).fetchone():
                    return conflict("ACCOUNT_CLAIM_RETIRED_CONTEXT")
                physical = self.current_context(ledger)
                if physical:
                    if row is None and physical[0] != context and not self._adoption_matches(channel, uid, p, physical):
                        return conflict("ACCOUNT_LEGACY_OWNER_UNCONFIRMED")
                    if row is not None and physical[0] == context:
                        return conflict("ACCOUNT_CLAIM_RETIRED_CONTEXT")
                    if physical[0] != context:
                        if not self._drained(locks, ledger, quiescent):
                            return conflict("ACCOUNT_CLAIM_BUSY")
                    version = max(version, physical[1] + int(physical[0] != context))
                if version > int((now + 60) * 1_000_000):
                    return conflict("CONTEXT_VERSION_INVALID")
                if physical and physical[0] != context:
                    db.execute("INSERT OR IGNORE INTO account_claim_retired VALUES(?,?,?)", (channel, uid, physical[0]))
                gen += 1
                db.execute("""INSERT INTO account_claim(
                        channel,uid,consumer_id,holder_id,generation,context_id,context_version,
                        release_fingerprint,claimed_at,last_seen_at,renewal_challenge,probe_id,probe_at
                    ) VALUES(?,?,?,?,?,?,?,NULL,?,?,?,NULL,NULL)
                    ON CONFLICT(channel,uid) DO UPDATE SET
                        consumer_id=excluded.consumer_id,holder_id=excluded.holder_id,generation=excluded.generation,
                        context_id=excluded.context_id,context_version=excluded.context_version,release_fingerprint=NULL,
                        claimed_at=excluded.claimed_at,last_seen_at=excluded.last_seen_at,
                        renewal_challenge=excluded.renewal_challenge,probe_id=NULL,probe_at=NULL""",
                           (channel, uid, p["consumer_id"], p["holder_id"], gen, context, version,
                            now, now, p["renewal_challenge"]))
            return {**result, "status": "granted", "generation": gen, "context_id": context,
                    "context_version": version, "renewal_challenge": p["renewal_challenge"]}

    def check_or_expire(self, channel, uid, *, ledger, adapter, quiescent=None, last_poll_at=None):
        """Probe silent claim holders and release seats with no heartbeat or delivery ACK."""
        from relay.file_gateway import FileGatewayError
        from relay.gateway_paths import CONTRACT, HEARTBEAT_SECONDS, OFFLINE_SECONDS
        from server.file_gateway_transport import CollectorNotReady

        now = self.publisher.clock()
        probe_after = OFFLINE_SECONDS / 2
        lease_timeout = OFFLINE_SECONDS
        with self.publisher.db() as db:
            row = db.execute("SELECT * FROM account_claim WHERE channel=? AND uid=?", (channel, uid)).fetchone()
        if not row or row["consumer_id"] is None:
            return False
        effective_seen = max(row["last_seen_at"] if row["last_seen_at"] is not None else 0.0, self.boot_at)
        probe_at = row["probe_at"] if (row["probe_at"] is not None and row["probe_at"] >= effective_seen) else None
        probe_id = row["probe_id"] if probe_at is not None else None
        if probe_id and adapter is not None:
            with adapter.store.db() as adb:
                acked = adb.execute(
                    "SELECT acked FROM ip_delivery WHERE scope=? AND id=?",
                    (adapter.store.scope, probe_id),
                ).fetchone()
            if acked and acked["acked"]:
                self.touch_delivery_ack(channel, uid, now=now)
                return False
        if now - effective_seen < probe_after:
            return False
        if probe_at is None:
            if adapter is None or ledger is None:
                return False
            with self.publisher.lock:
                with self.publisher.db() as db:
                    latest_row = db.execute(
                        "SELECT * FROM account_claim WHERE channel=? AND uid=?", (channel, uid)
                    ).fetchone()
                if (not latest_row or latest_row["consumer_id"] != row["consumer_id"]
                        or latest_row["generation"] != row["generation"]):
                    return False
                latest_seen = max(
                    latest_row["last_seen_at"] if latest_row["last_seen_at"] is not None else 0.0,
                    self.boot_at,
                )
                if (now - latest_seen < probe_after
                        or (latest_row["probe_at"] is not None and latest_row["probe_at"] >= latest_seen)):
                    return False
                chosen_probe_id = None
                pending_fn = getattr(getattr(adapter, "outbound", None), "pending", None)
                try:
                    has_remote_pending = bool(callable(pending_fn) and pending_fn() > 0)
                except (OSError, FileGatewayError):
                    return False
                if has_remote_pending:
                    with adapter.store.db() as adb:
                        unacked = adb.execute(
                            "SELECT id FROM ip_delivery WHERE scope=? AND acked=0 ORDER BY last_at DESC LIMIT 1",
                            (adapter.store.scope,),
                        ).fetchone()
                    if unacked:
                        chosen_probe_id = unacked["id"]
                if chosen_probe_id is None:
                    try:
                        with ledger._db() as ldb:
                            latest = ledger._latest_reset(ldb)
                            epoch = latest["account_epoch"] if latest else 0
                            snap = ledger._reset_snapshot(
                                ldb, {"account_epoch": epoch}, adapter.store.source_highwater, 0
                            )
                        state = {
                            "context_id": latest_row["context_id"],
                            "context_version": latest_row["context_version"],
                            "account_epoch": epoch,
                            "peers": snap["peers"],
                            "source_highwater": snap["published_source_highwater"],
                        }
                        if latest_row["renewal_challenge"]:
                            state["renewal_challenge"] = latest_row["renewal_challenge"]
                        chosen_probe_id = f"ip-context-lease-{latest_row['generation']}-{uuid.uuid4().hex}"
                        adapter.publish_manifest(
                            {"contract": CONTRACT, "op": "context_ready", **state},
                            message_id=chosen_probe_id,
                        )
                    except (OSError, FileGatewayError, CollectorNotReady, ValueError):
                        return False
                stamp = self.publisher.clock()
                with self.publisher.db() as db:
                    db.execute(
                        "UPDATE account_claim SET probe_id=?, probe_at=? "
                        "WHERE channel=? AND uid=? AND consumer_id=? AND generation=? "
                        "AND (probe_at IS NULL OR probe_at < ?)",
                        (chosen_probe_id, stamp, channel, uid, latest_row["consumer_id"],
                         latest_row["generation"], latest_seen),
                    )
                return False
        if now - effective_seen < lease_timeout or now - probe_at < probe_after:
            return False
        deadline = max(effective_seen + lease_timeout, probe_at + probe_after, probe_at + HEARTBEAT_SECONDS)
        poll_ok = getattr(adapter, "last_control_poll_ok", None) is True
        if (not poll_ok or last_poll_at is None or last_poll_at < deadline
                or not (0 <= now - last_poll_at < OFFLINE_SECONDS)):
            return False
        with ExitStack() as locks, self.publisher.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM account_claim WHERE channel=? AND uid=?", (channel, uid)).fetchone()
            if (not current or current["consumer_id"] != row["consumer_id"]
                    or current["generation"] != row["generation"]):
                return False
            cur_seen = max(current["last_seen_at"] if current["last_seen_at"] is not None else 0.0, self.boot_at)
            cur_probe = current["probe_at"] if (current["probe_at"] is not None and current["probe_at"] >= cur_seen) else None
            if cur_probe is None or now - cur_seen < lease_timeout or now - cur_probe < probe_after:
                return False
            if not self._drained(locks, ledger, quiescent):
                return False
            if current["context_id"]:
                db.execute("INSERT OR IGNORE INTO account_claim_retired VALUES(?,?,?)",
                           (channel, uid, current["context_id"]))
            db.execute(
                """UPDATE account_claim SET consumer_id=NULL, holder_id=NULL, generation=generation+1,
                   context_id=NULL, context_version=NULL, release_fingerprint=NULL,
                   claimed_at=NULL, last_seen_at=NULL, renewal_challenge=NULL, probe_id=NULL, probe_at=NULL
                   WHERE channel=? AND uid=?""",
                (channel, uid),
            )
        log.warning(
            "Released stale account claim on %s:%s (holder=%s, generation=%d -> %d)",
            channel, uid, row["holder_id"], row["generation"], row["generation"] + 1,
        )
        return True
