from contextlib import closing, contextmanager
from functools import partial


class CaptureCoordination:
    @property
    def retained_cleanup_error(self):
        return next(iter(self._retained_cleanup_errors.values()), None)

    def _clear_fsid_error(self, grant_id):
        key = self._OWNER_PREFIX + grant_id
        if self._retained_cleanup_errors.get(key) == "CAPTURE_RETAINED_FSID_UNAVAILABLE":
            del self._retained_cleanup_errors[key]

    def _retained_path(self, owner):
        grant_id = owner["grant_id"]
        if (owner["version"] not in (1, 2) or owner["owner_user_id"] != self.host.keys.owner_id
                or owner["workbench_id"] != self.host.workbench
                or not isinstance(owner["native_uid"], str) or not owner["native_uid"]
                or not isinstance(grant_id, str) or len(grant_id) != 64
                or any(c not in "0123456789abcdef" for c in grant_id)
                or owner["source_kind"] != "native-capture-source-v1"
                or owner["relative_root"] != "wechat-capture/" + grant_id):
            raise capture.ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
        root = self.host.root / owner["relative_root"]
        path = root / "capture.sqlite3"
        persistent = owner["version"] == 2
        if (capture._capture_path_identity(root, directory=True, persistent=persistent) != owner["root_identity"] or
                capture._capture_path_identity(path, persistent=persistent) != owner["db_identity"]):
            raise capture.ProtocolError("CAPTURE_RETAINED_FILE_CHANGED")
        capture._capture_private_paths(root)
        return path

    @contextmanager
    def _retained_db(self, owner, *, readonly=False):
        path = self._retained_path(owner)
        mode = "ro" if readonly else "rw"
        db = capture.sqlite3.connect(capture.Path(capture.os.path.abspath(path)).as_uri() + "?mode=" + mode, uri=True, timeout=15)
        db.row_factory = capture.sqlite3.Row
        with closing(db), db:
            self._retained_path(owner)
            meta = dict(db.execute("SELECT key,value FROM capture_meta WHERE key IN ('grant','source_kind')"))
            if meta != {"grant": owner["grant_id"], "source_kind": owner["source_kind"]}:
                raise capture.ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
            yield db
            self._retained_path(owner)

    def _owner_snapshot(self, grant, root, *, legacy):
        if not self.authorized(grant):
            raise capture.ProtocolError("CAPTURE_RETAINED_GRANT_CHANGED")
        owner = {"version": 1, "owner_user_id": grant.owner_user_id,
                 "workbench_id": grant.workbench_id, "native_uid": grant.account_uid,
                 "grant_id": grant.grant_id, "relative_root": "wechat-capture/" + grant.grant_id,
                 "source_kind": "native-capture-source-v1",
                 "root_identity": capture._capture_path_identity(root, directory=True, persistent=False),
                 "db_identity": capture._capture_path_identity(root / "capture.sqlite3", persistent=False)}
        if legacy:
            capture._capture_private_paths(root)
        with self._retained_db(owner, readonly=True):
            pass  # Verify original metadata before constructors can initialize it.
        if not self.authorized(grant):
            raise capture.ProtocolError("CAPTURE_RETAINED_GRANT_CHANGED")
        return owner

    def _persistent_owner(self, owner):
        path = self._retained_path(owner)
        upgraded = {**owner, "version": 2,
                    "root_identity": capture._capture_path_identity(path.parent, directory=True),
                    "db_identity": capture._capture_path_identity(path)}
        self._retained_path(owner)  # Recheck the old evidence before replacing it.
        with self._retained_db(upgraded, readonly=True):
            pass
        return upgraded

    def _upgrade_owner(self, owner):
        if owner["version"] != 1:
            return owner
        with self._retained_db(owner, readonly=True):
            pass
        capture._capture_private_paths(self.host.root / owner["relative_root"])
        upgraded = self._persistent_owner(owner)
        key = self._OWNER_PREFIX + owner["grant_id"]
        with self.host.store._tx() as db:
            old = db.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
            if old is None or capture.json.loads(old[0]) != owner:
                raise capture.ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
            changed = db.execute("UPDATE settings SET value_json=?,updated_ms=?,updated_by=? "
                "WHERE key=? AND value_json=?", (capture.json.dumps(upgraded), int(self.host.clock() * 1000),
                "system:capture", key, old[0])).rowcount
            if changed != 1:
                raise capture.ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
        return upgraded

    def _register_owner(self, grant, root, *, legacy=False):
        snapshot = self._owner_snapshot(grant, root, legacy=legacy)
        try:
            owner = self._persistent_owner(snapshot)
        except capture._CaptureFsidUnavailable as exc:
            self._live_owners[grant.grant_id] = snapshot
            self._retained_cleanup_errors[self._OWNER_PREFIX + grant.grant_id] = str(exc)
            return False
        key = self._OWNER_PREFIX + grant.grant_id
        from .retention import _INSERT_OWNER, _owner_registration
        with _owner_registration(self.host.store, key) as (db, old):
            if old and capture.json.loads(old[0]) != owner:
                raise capture.ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
            db.execute(_INSERT_OWNER,
                       (key, capture.json.dumps(owner), int(self.host.clock() * 1000), "system:capture"))
        self._live_owners.pop(grant.grant_id, None)
        self._clear_fsid_error(grant.grant_id)
        return True

    def _check_registered_owner(self, grant, owner):
        if owner["grant_id"] != grant.grant_id or owner["native_uid"] != grant.account_uid:
            raise capture.ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
        try:
            owner = self._upgrade_owner(owner)
            with self._retained_db(owner, readonly=True):
                pass
        except capture._CaptureFsidUnavailable as exc:
            # Current explicit authorization can keep the original business path
            # alive, but cannot grant cleanup or silently rebind the stored owner.
            snapshot = self._owner_snapshot(grant, self.host.root / owner["relative_root"], legacy=True)
            for field in ("root_identity", "db_identity"):
                expected = owner[field][1] if owner["version"] == 1 else owner[field]["inode"]
                if snapshot[field][1] != expected:
                    raise capture.ProtocolError("CAPTURE_RETAINED_FILE_CHANGED")
            self._live_owners[grant.grant_id] = snapshot
            self._retained_cleanup_errors[self._OWNER_PREFIX + grant.grant_id] = str(exc)
            return False
        self._live_owners.pop(grant.grant_id, None)
        self._clear_fsid_error(grant.grant_id)
        return True

    def cleanup_retained(self):
        """Only recorded local paths; never reconstruct a transport or grant."""
        from .capture_retention import load_capture_transport
        self._retained_cleanup_errors.clear()
        for entry in self.host.store.settings_list_prefix(self._OWNER_PREFIX):
            try:
                owner = entry["value"]
                if entry["key"] != self._OWNER_PREFIX + owner["grant_id"]:
                    raise capture.ProtocolError("CAPTURE_RETAINED_OWNER_MISMATCH")
                producer = self.producers.get(owner["grant_id"])
                with producer.lock if producer else capture.nullcontext():
                    owner = self._upgrade_owner(owner)
                    data_dir = getattr(self.host, "data_dir", None)
                    if data_dir is not None:
                        transport = load_capture_transport(self.host.store, data_dir, owner["grant_id"])
                        if transport is not None:
                            transport.cleanup(int(self.host.clock() * 1000), 200)
                    capture._expire_capture_replicas(self.host.store, lambda: self._retained_db(owner), self.host.clock)
            except (OSError, ValueError, TypeError, KeyError, capture.sqlite3.Error) as exc:
                self._retained_cleanup_errors[entry["key"]] = str(exc) if isinstance(exc, capture.ProtocolError) else type(exc).__name__

    def authorized(self, grant):
        try:
            grants, _ = capture.load_grants_file(self.grant_path, self.host.keys.owner_id)
            return any(g.grant_id == grant.grant_id and g.workbench_id == self.host.workbench for g in grants)
        except (OSError, ValueError, TypeError):
            return False

    def _io_authorized(self, grant):
        return (self._host_lease is not None and self.authorized(grant)
                and self.host.capture is self and self.host._running(self._host_lease))

    def _account_id(self, grant):
        rows = [r for r in self.host.rows() if r["channel"] == "wechat" and str(r["self_uid"]) == grant.account_uid
                and r["state"] in ("running", "degraded")]
        return rows[0]["id"] if len(rows) == 1 else None

    def _online(self, grant):
        account_id = self._account_id(grant)
        return account_id is not None and self.host.online(account_id, grant.account_uid)

    def _uplink_gate(self, grant):
        account_id = self._account_id(grant)
        return capture.wechat_uplink(self.host.store, account_id, grant.account_uid) if account_id is not None else None

    def tick(self):
        from .wechat_transport import WechatCaptureTransport
        from .capture_retention import PREFIX, load_capture_transport, probe_publication, register_capture_transport
        try:
            self.cleanup_retained()
            grants, backfill = capture.load_grants_file(self.grant_path, self.host.keys.owner_id)
            if any(g.workbench_id != self.host.workbench for g in grants):
                raise capture.ProtocolError("CAPTURE_WORKBENCH_NOT_LOCAL")
            wanted = {g.grant_id: g for g in grants}
            self.producers = {key: value for key, value in self.producers.items() if key in wanted}
            self._live_owners = {key: value for key, value in self._live_owners.items() if key in wanted}
            for identity, grant in wanted.items():
                cleanup_enabled = True
                if identity in self._live_owners:
                    with self._retained_db(self._live_owners[identity], readonly=True):
                        pass
                    cleanup_enabled = False
                owner = self.host.store.settings_get(self._OWNER_PREFIX + identity)
                if owner is not None:
                    cleanup_enabled = self._check_registered_owner(grant, owner)
                elif identity in self._live_owners:
                    cleanup_enabled = self._register_owner(grant, self.host.root / "wechat-capture" / identity, legacy=True)
                data_dir = getattr(self.host, "data_dir", None)
                transport_owner = None
                if data_dir is not None:
                    registered = self.host.store.settings_get(PREFIX + identity)
                    if registered is not None:
                        proof = probe_publication(self.host.root / "wechat-capture" / identity)
                        if proof[1] != registered["publication_identity"]["inode"]:
                            raise capture.ProtocolError("CAPTURE_RETAINED_FILE_CHANGED")
                    if cleanup_enabled:
                        try:
                            transport_owner = load_capture_transport(self.host.store, data_dir, identity)
                        except capture._CaptureFsidUnavailable as exc:
                            cleanup_enabled = False
                            self._retained_cleanup_errors[self._OWNER_PREFIX + identity] = str(exc)
                if identity not in self.producers:
                    root = self.host.root/"wechat-capture"/identity
                    fresh = capture._capture_path_identity(root/"capture.sqlite3", allow_missing=True, persistent=False) is None
                    if not fresh and owner is None:
                        cleanup_enabled = self._register_owner(grant, root, legacy=True)
                    if (root / "publication.sqlite3").exists() or (root / "publication.sqlite3").is_symlink():
                        probe_publication(root)
                    paths = capture.capture_paths(grant)
                    binding = self.host.keys.binding(grant.workbench_id, grant.account_uid, channel="wechat")
                    adapter = WechatCaptureTransport(binding, self.host.client(paths["capture_down"]),
                        self.host.client(paths["capture_up"]), root/"publication.sqlite3", role="collector",
                        institution_owner=self.host.keys.owner_id, clock=self.host.clock,
                        resolve_gate=lambda g=grant: self._uplink_gate(g))
                    authorized = partial(self._io_authorized, grant)
                    # The SDK keeps collector I/O paused until a live host
                    # supplies authority. The producer also checks account
                    # availability and the publication switch for message data.
                    adapter.readiness_guard = adapter.publication_guard = authorized
                    producer = capture.WechatCaptureProducer(store=self.host.store, grant=grant, adapter=adapter,
                        root=root, media_provider=self.host.media_provider, clock=self.host.clock,
                        online_guard=lambda g=grant: self._online(g), refresher=self.refresher,
                        authorized_guard=authorized)
                    if fresh:
                        cleanup_enabled = self._register_owner(grant, root)
                    self.producers[identity] = producer
                producer = self.producers[identity]
                producer.retention_cleanup_enabled = cleanup_enabled
                if data_dir is not None and cleanup_enabled:
                    if transport_owner is None or producer.transport_retention_owner is None:
                        if not self.authorized(grant):
                            raise capture.ProtocolError("CAPTURE_RETAINED_GRANT_CHANGED")
                        try:
                            transport_owner = register_capture_transport(self.host.store, data_dir, producer.root,
                                self.host.store.settings_get(self._OWNER_PREFIX + identity), producer.adapter,
                                int(self.host.clock() * 1000))
                        except capture._CaptureFsidUnavailable as exc:
                            producer.retention_cleanup_enabled = False
                            self._retained_cleanup_errors[self._OWNER_PREFIX + identity] = str(exc)
                    producer.transport_retention_owner = transport_owner
                else:
                    producer.transport_retention_owner = None
                for request in backfill:
                    if request["grant_id"] == identity:
                        producer.request_backfill(request["native_id"], request["ext_msg_id"])
                producer.tick()
            self.error = None
        except Exception as exc:
            self.error = str(exc) if isinstance(exc, capture.ProtocolError) else type(exc).__name__
            # Do not retain a cached grant as authority after a bad file update.
            for producer in self.producers.values():
                producer.ready_until = 0
                producer.active_native_ids = frozenset()

    def status(self):
        return {"configured": bool(self.grant_path), "error": self.error,
                "retained_cleanup_error": self.retained_cleanup_error,
                "workers": [producer.status() for producer in list(self.producers.values())]}


from . import capture  # Keep legacy dependency injection working in either module import order.
