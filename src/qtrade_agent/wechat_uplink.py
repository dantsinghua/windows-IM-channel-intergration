"""Collector-owned WeChat publication policy, scoped to slots and durable native queues."""

import threading
import hashlib
import json
from contextlib import contextmanager

_MISSING = object()
_INVALID = object()
_SCOPE = "wechat.uplink.native."
def _read(db, key):
    row = db.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return _MISSING
    try:
        return json.loads(row[0])
    except (ValueError, TypeError):
        return _INVALID


def _write(db, key, value, actor, clock):
    db.execute("INSERT INTO settings(key,value_json,updated_ms,updated_by) VALUES(?,?,?,?) "
               "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,"
               "updated_ms=excluded.updated_ms,updated_by=excluded.updated_by",
               (key, json.dumps(value, separators=(",", ":")), clock(), actor))


def _scope_key(uid):
    return _SCOPE + hashlib.sha256(uid.encode("utf-8")).hexdigest()


def _valid_scope(value):
    return (isinstance(value, dict) and set(value) == {"owner", "slots"}
            and (value["owner"] is None or isinstance(value["owner"], str) and value["owner"])
            and isinstance(value["slots"], dict)
            and (value["owner"] is None or value["owner"] in value["slots"])
            and all(isinstance(slot, str) and slot and (flag is None or type(flag) is bool)
                    for slot, flag in value["slots"].items()))


def _held(value):
    return value is not _MISSING and value is not True


def _enabled(slot, scope, account_id):
    return not _held(slot) and (scope is None or (scope is not _INVALID and False not in scope["slots"].values()))

class WechatUplinkPaused(Exception):
    """Keep this packet pending without attempting a network write."""


class WechatUplinkConflict(Exception):
    """A different slot owns a pause, or the stored binding cannot be proved."""

class WechatUplink:
    def __init__(self, policies, account_id, uid):
        self.policies = policies
        self.account_id, self.uid = account_id, uid
        self.key = "wechat.uplink." + account_id
        self.active = 0

    def enabled(self):
        p = self.policies
        with p.condition:
            return _enabled(p.slots[self.account_id], p.scopes.get(self.uid), self.account_id)

    @contextmanager
    def publication(self):
        p = self.policies
        with p.condition:
            enabled = self.enabled() and (not self.uid or p.scopes[self.uid]["owner"] == self.account_id)
            if enabled:
                self.active += 1
        try:
            yield enabled
        finally:
            if enabled:
                with p.condition:
                    self.active -= 1
                    if not self.active:
                        p.condition.notify_all()

    def save(self, enabled, actor):
        if type(enabled) is not bool:
            raise ValueError("Invalid WeChat uplink setting")
        p, slot, uid = self.policies, self.account_id, self.uid
        while True:
            # The two durable keys and any old UID holds released by their own
            # slot are one commit. A different slot can never release those holds.
            with p.store._tx_lock, p.condition:
                changes = {}
                with p.store._tx() as db:
                    row = db.execute("SELECT self_uid FROM accounts WHERE channel='wechat' AND id=? "
                                     "AND deleted_ms IS NULL", (slot,)).fetchone()
                    if row is None or str(row[0] or "") != uid:
                        raise WechatUplinkConflict("wechat_uplink_identity_changed")
                    keys = {r[0] for r in db.execute("SELECT key FROM settings WHERE key GLOB ?", (_SCOPE + "*",))}
                    current = _scope_key(uid) if uid else None
                    if current:
                        keys.add(current)
                    historic = {}
                    if not enabled:
                        rows = db.execute("SELECT DISTINCT native_uid FROM native_capture_source WHERE account_id=?", (slot,))
                        historic = {_scope_key(row[0]): row[0] for row in rows if row[0]}
                        keys.update(historic)
                    for key in keys:
                        scope = p._load_scope(db, slot, historic[key]) if key in historic else self._scope(db, key, current)
                        if scope is _INVALID:
                            if key == current:
                                raise WechatUplinkConflict("wechat_uplink_binding_invalid")
                            continue
                        slots = dict(scope["slots"])
                        if key == current and enabled and False in slots.values() and slots.get(slot) is None:
                            raise WechatUplinkConflict("wechat_uplink_owner_paused")
                        if enabled:
                            if key == current or slots.get(slot) is False:
                                slots[slot] = True
                        elif key == current or key in historic or slot in slots:
                            slots[slot] = False
                        if key == current or slots != scope["slots"]:
                            changes[key] = {"owner": scope["owner"], "slots": slots}
                    prior = p.prior_close(slot, changes)
                    if prior is None:
                        for key, value in changes.items():
                            _write(db, key, value, actor, p.store._clock)
                        _write(db, self.key, enabled, actor, p.store._clock)
                if prior is None:
                    p.slots[slot] = enabled
                    for registered_uid in p.scopes:
                        changed = changes.get(_scope_key(registered_uid))
                        if changed is not None:
                            p.scopes[registered_uid] = changed
                    if enabled:
                        return self.enabled()
                    ticket = threading.Event()
                    p.drains[ticket] = (slot, frozenset(changes))
                    break
            prior.wait()
        with p.condition:
            try:
                p.condition.wait_for(lambda: not any(g.active for g in p.gates.values()
                    if g.account_id == slot or g.uid and _scope_key(g.uid) in changes))
                return self.enabled()
            finally:
                p.drains.pop(ticket)
                ticket.set()

    def _scope(self, db, key, current):
        if key == current:
            return self.policies._load_scope(db, self.account_id, self.uid)
        value = _read(db, key)
        return value if _valid_scope(value) else _INVALID

_registry_lock = threading.Lock()

class _Policies:
    def __init__(self, store):
        self.store = store
        self.condition = threading.Condition()
        self.drains = {}
        self.gates = {}
        self.scopes = {}
        self.slots = {}

    def _load_scope(self, db, account_id, uid):
        key = _scope_key(uid)
        scope = _read(db, key)
        if scope is not _MISSING:
            if not _valid_scope(scope):
                return _INVALID
            for owner in scope["slots"]:
                value = _read(db, "wechat.uplink." + owner)
                if _held(value):
                    scope["slots"][owner] = False
            return scope
        # Only a known privacy hold affects another slot. An open or never
        # configured prior account keeps ordinary legacy migration behavior.
        others = db.execute(
            "SELECT id FROM accounts WHERE channel='wechat' AND self_uid=? AND id<>? "
            "UNION SELECT account_id FROM native_capture_source WHERE native_uid=? AND account_id<>?",
            (uid, account_id, uid, account_id),
        )
        slots = {row[0]: False for row in others if _held(_read(db, "wechat.uplink." + row[0]))}
        return {"owner": None, "slots": slots}

    def prior_close(self, slot, keys):
        return next((ticket for ticket, (owner, scopes) in self.drains.items()
                     if owner == slot or not scopes.isdisjoint(keys)), None)

    def register(self, account_id, uid, bind):
        pair = (account_id, uid)
        with self.condition:
            gate = self.gates.get(pair)
            scope = self.scopes.get(uid)
            if gate and (not bind or not uid or scope is _INVALID or scope["owner"] == account_id):
                return gate

        # Always acquire the Store transaction lock before the condition.
        # No worker acquires either while holding a network admission open to wait on a writer.
        with self.store._tx_lock, self.condition:
            with self.store._tx() as db:
                slot = _read(db, "wechat.uplink." + account_id)
                if uid:
                    scope = self._load_scope(db, account_id, uid)
                    if scope is not _INVALID:
                        owners = [r[0] for r in db.execute(
                            "SELECT id FROM accounts WHERE channel='wechat' AND self_uid=? AND enabled=1 "
                            "AND deleted_ms IS NULL AND state IN ('running','degraded')", (uid,))]
                        slots = dict(scope["slots"])
                        if _held(slot):
                            slots[account_id] = False
                        owner = scope["owner"]
                        if bind and owners == [account_id] and owner != account_id:
                            owner = account_id
                            slots.setdefault(owner, None)
                        next_scope = {"owner": owner, "slots": slots}
                        if next_scope != scope or (scope["owner"] is None and (owner or slots)):
                            _write(db, _scope_key(uid), next_scope, "system:wechat-uplink", self.store._clock)
                        scope = next_scope
            self.slots[account_id] = slot
            if uid:
                self.scopes[uid] = scope
            if pair not in self.gates:
                self.gates[pair] = WechatUplink(self, account_id, uid)
            return self.gates[pair]

def _policies(store):
    with _registry_lock:
        policies = getattr(store, "_wechat_uplink_policies", None)
        if policies is None:
            policies = store._wechat_uplink_policies = _Policies(store)
    return policies


def wechat_uplink(store, account_id, uid=None, *, bind=True):
    if uid is None:
        row = store.get_account_full(account_id)
        uid = str((row or {}).get("self_uid") or "")
    return _policies(store).register(account_id, uid, bind)


def confirmed_wechat_uplink(store, account_id):
    # A GET never claims a binding or returns halfway through a durable close.
    policies = _policies(store)
    while True:
        with store._tx_lock, policies.condition:
            row = store.get_account_full(account_id)
            if row is None or row.get("deleted_ms") or row["channel"] != "wechat":
                raise WechatUplinkConflict("wechat_uplink_identity_changed")
            uid = str(row.get("self_uid") or "")
            prior = policies.prior_close(account_id, {_scope_key(uid)} if uid else set())
            if prior is None:
                scope = policies._load_scope(store.con, account_id, uid) if uid else None
                return _enabled(_read(store.con, "wechat.uplink." + account_id), scope, account_id)
        prior.wait()
