class CommandRecovery:
    def recover_originals(self, host, limit=16):
        """Run in the existing tick. Read-only probes precede any receiver audit write."""
        self._require_ready()
        account = host.port._account()
        if not account or not host.port.quiescent() or not host.bus.account_quiescent(account["id"]):
            return
        try:
            # Check for a previous process still holding the claim. Reconcile
            # later takes its own lock and rechecks the exact command/terminal.
            with receiver.account_lock(self.ledger.path, self.binding, blocking=False):
                pass
        except BlockingIOError:
            return
        self._recover_previous_generation(host, limit)
        now = receiver.time.monotonic()
        recent = host.store.recent_qidian_actions(account["id"], host.port.identity_epoch, limit)
        marker = tuple((r["proof_seq"],r["native_seq"]) for r in recent)
        changed = marker != getattr(self, "_last_evidence", ())
        if changed or now >= getattr(self, "_next_scan", 0):
            cursor = getattr(self, "_scan_row", 0)
            with self.ledger._db() as db:
                rows = db.execute("""SELECT rowid AS position,command_json,updated,evidence FROM rx_command
                    WHERE scope=? AND status IN ('pending','unknown') AND rowid>? ORDER BY rowid LIMIT ?""",
                    (self.ledger.scope, cursor, limit)).fetchall()
                page_count = len(rows)
                if rows:
                    self._scan_row = rows[-1]["position"]
                if changed and recent:
                    self._last_evidence = marker
                    keys = [r["command_id"] for r in recent]
                    extra = db.execute("""SELECT rowid AS position,command_json,updated,evidence FROM rx_command
                        WHERE scope=? AND status IN ('pending','unknown') AND command_id IN ("""
                        + ",".join("?" for k in keys) + ")", [self.ledger.scope,*keys]).fetchall()
                    rows = list({r["position"]:r for r in [*extra,*rows]}.values())
            progress = False
            for row in rows:
                command = receiver.json.loads(row["command_json"])
                if not host.port._private(command) or not isinstance(command.get("text"), str):
                    continue
                self._require_ready()
                outcome = self.native_reconcile(command)
                if outcome.get("status") in ("sent", "failed", "cancelled"):
                    self.ledger.reconcile(command, self.native_reconcile)
                    progress = True
            if rows:
                host.progress["private_unresolved_reason"] = rows[0]["evidence"]
                host.progress["private_unresolved_age_s"] = max(0, self.ledger.clock()-rows[0]["updated"])
            if page_count < limit:
                self._scan_row = 0
                delay = 1 if progress else min(30, 2*getattr(self, "_scan_delay", 0.5))
                self._scan_delay, self._next_scan = delay, now+delay
        self._recover_receipts(host, limit)

    def _recover_previous_generation(self, host, limit):
        from .retention import HOST_OWNER_PREFIX, load_host_owner
        owner = host.retention_owner
        if owner is None or not owner.record["native_epoch"]:
            return
        now = receiver.time.monotonic()
        if now < getattr(self, "_archive_poll_at", 0):
            return
        self._archive_poll_at = now+2
        current = owner.record
        same_binding = ("institution_id","owner_user_id","workbench_id","channel","account_id","native_uid")
        registered = [e["value"] for e in host.store.settings_list_prefix(HOST_OWNER_PREFIX)]
        previous = sorted((r for r in registered if all(r.get(k) == current[k] for k in same_binding)
                           and type(r.get("native_epoch")) is int and 0 <= r["native_epoch"] < current["native_epoch"]),
                          key=lambda r:r["native_epoch"])
        if not previous:
            return
        index = getattr(self, "_archive_index", 0) % len(previous)
        self._archive_index = index+1
        record = previous[index]
        archived = load_host_owner(host.store, owner.data_dir, owner.data_dir/record["relative_root"])
        if archived is None or archived.record != record:
            raise receiver.ProtocolError("ARCHIVE_OWNER_UNVERIFIED")
        with archived.lock():
            old = receiver.QidianReceiverLedger(archived.root/"receiver.sqlite3", self.binding, clock=self.ledger.clock)
            old.action_conflict = self.ledger.action_conflict
            try:
                with receiver.account_lock(old.path, self.binding, blocking=False):
                    pass
            except BlockingIOError:
                return
            with archived.db() as meta, old._db() as db:
                pos = meta.execute("SELECT value FROM host_meta WHERE key='archive_proof_cursor'").fetchone()
                rows = db.execute("""SELECT rowid AS pos,* FROM rx_command WHERE scope=? AND rowid>?
                    AND status IN ('pending','unknown','sent') ORDER BY rowid LIMIT ?""",
                    (old.scope,int(pos[0]) if pos else 0,limit)).fetchall()
            route = None
            for row in rows:
                self._require_ready()
                command = receiver.json.loads(row["command_json"])
                if command.get("transport") != "oss" or not host.port._private(command) or not isinstance(command.get("text"), str):
                    continue
                proof = host.port.native_reconcile(command)
                if proof.get("status") != "sent" or old._fingerprint(command) != row["fingerprint"]:
                    continue
                trace = proof["evidence"].removeprefix("qidian-native-action:")
                if not any(r["trace_id"] == trace and r["identity_epoch"] == record["native_epoch"]
                           for r in host.store.qidian_claims(record["account_id"],command["command_id"])):
                    continue
                debt_key = "archive_receipt." + trace
                with archived.db() as meta:
                    if row["status"] == "sent":
                        if meta.execute("SELECT 1 FROM host_meta WHERE key=?", (debt_key,)).fetchone() is None:
                            continue
                    else:
                        meta.execute("INSERT OR IGNORE INTO host_meta VALUES(?,'pending')", (debt_key,))
                resolved = old.reconcile(command, host.port.native_reconcile)
                if (resolved.get("status") != "sent" or resolved.get("native_id") != proof["native_id"]
                        or resolved.get("executed_at") != proof["executed_at"]):
                    continue
                if route is None:
                    active = self.adapters["oss"]
                    route = receiver.QidianTransport(self.binding, active.inbound, active.outbound,
                                            archived.root/"publication.sqlite3", role="collector",
                                            institution_owner=active.institution_owner, clock=old.clock)
                    route.readiness_guard = route.publication_guard = self.readiness_guard
                    if (route.store.scope != record["files"]["publication.sqlite3"]["scope"]
                            or old.scope != record["files"]["receiver.sqlite3"]["scope"]):
                        raise receiver.ProtocolError("ARCHIVE_ROUTE_UNVERIFIED")
                receipt = route.queue_receipt(command, resolved)
                route.flush_original_receipt(receipt)
                with archived.db() as meta:
                    meta.execute("DELETE FROM host_meta WHERE key=?", (debt_key,))
            with archived.db() as meta:
                resume = rows[-1]["pos"] if len(rows) == limit else 0
                if resume != (int(pos[0]) if pos else 0):
                    meta.execute("""INSERT INTO host_meta VALUES('archive_proof_cursor',?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(resume),))

    def _recover_receipts(self, host, limit):
        with host._db() as meta, self.ledger._db() as db:
            cursor = meta.execute("SELECT value FROM host_meta WHERE key='private_receipt_cursor'").fetchone()
            if cursor is None:
                end = db.execute("SELECT COALESCE(MAX(seq),0) FROM rx_audit WHERE scope=?", (self.ledger.scope,)).fetchone()[0]
                meta.execute("INSERT OR IGNORE INTO host_meta VALUES('private_receipt_boundary',?)", (str(end),))
                meta.execute("INSERT OR IGNORE INTO host_meta VALUES('private_receipt_cursor','0')")
                meta.commit()
            last = int(cursor[0]) if cursor else 0
            boundary = int(meta.execute("SELECT value FROM host_meta WHERE key='private_receipt_boundary'").fetchone()[0])
            rows = db.execute("""SELECT a.seq,a.status AS audited,c.* FROM rx_audit a
                JOIN rx_command c USING(scope,command_id) WHERE a.scope=? AND a.seq>? ORDER BY a.seq LIMIT ?""",
                (self.ledger.scope, last, limit)).fetchall()
            for row in rows:
                self._require_ready()
                command = receiver.json.loads(row["command_json"])
                if (row["audited"] == row["status"] and row["status"] in ("sent","failed","cancelled","unknown")
                        and isinstance(command.get("text"), str) and host.port._private(command)):
                    if self.ledger._fingerprint(command) != row["fingerprint"]:
                        raise receiver.ProtocolError("RECEIPT_RECOVERY_IDENTITY_CONFLICT")
                    reply = self.adapters[command["transport"]]
                    if row["seq"] > boundary or self._has_receipt_debt(reply, command, row["status"]):
                        outcome = self.ledger._result(db, command, row["status"], row["evidence"])
                        if outcome.get("evidence") == "qidian-native-action-conflict":
                            raise receiver.ProtocolError("NATIVE_ACTION_MAPPING_CONFLICT")
                        reply.queue_receipt(command, outcome)
                meta.execute("UPDATE host_meta SET value=? WHERE key='private_receipt_cursor' AND CAST(value AS INTEGER)<?",
                             (str(row["seq"]),row["seq"]))
                meta.commit()

    @staticmethod
    def _has_receipt_debt(reply, command, status):
        with reply.store.db() as db:
            # An unacknowledged original or an earlier unknown receipt establishes
            # debt. A detached historic terminal on first takeover does not.
            source = db.execute("""SELECT 1 FROM tx_message WHERE scope=? AND kind='command' AND acked=0
                AND json_extract(data,'$.command_id')=? LIMIT 1""",
                (reply.store.scope, command["command_id"])).fetchone()
            previous = db.execute("""SELECT 1 FROM tx_publication WHERE scope=? AND route=?
                AND json_extract(data,'$.command_id')=? AND json_extract(data,'$.payload.status')='unknown' LIMIT 1""",
                (reply.store.scope, reply.route, command["command_id"])).fetchone()
        return bool(source or previous and status == "sent")

    def _run_ready(self, limit, progress):
        errors = progress["errors"]
        self._require_ready()
        try:
            self.flush_deferred()
            self.progress_session_resets()
        except receiver.CollectorNotReady:
            raise
        except Exception as exc:
            errors.append("DEFERRED_OR_RESET_PROGRESS_PENDING")
            if not receiver.publication_network_error(exc):
                result = self.receive_only(limit=limit)
                result["errors"] = errors + result["errors"]
                return result
        order = {"session_reset": 0, "cancel": 1, "query": 2, "command": 3}
        inputs = self._oss_inputs(limit, errors)
        if any(adapter.background_errors.get("context") for adapter in self.adapters.values()):
            errors.append("CONTEXT_IDENTITY_CONFLICT")
        for env, source, fingerprint, adapter, token in sorted(inputs, key=lambda item: order.get(item[0]["kind"], 4)):
            try:
                self._require_ready()
                if self.ledger.source_done(source, fingerprint):
                    adapter.ack(token)
                    continue
                if not adapter.verified_pending(token, env):
                    raise receiver.ProtocolError("PENDING_SOURCE_IDENTITY_CONFLICT")
                kind, command = env["kind"], env["payload"]
                self.codec._validate(env, allow_expired=kind == "command")
                reply = self.adapters.get(command.get("transport"))
                if kind not in order or reply is None:
                    raise receiver.ProtocolError("ORIGINAL_REPLY_ROUTE_UNAVAILABLE")
                self._require_ready()
                if kind == "session_reset":
                    ack = self.ledger.session_reset(command, native_quiescent=self.native_quiescent,
                                                    published_source_highwater=reply.store.source_highwater)
                    self._require_ready()
                    reply.queue_session_reset_ack(ack)
                else:
                    if kind == "command" and command["expires_at"] <= self.ledger.clock():
                        outcome = self.ledger.settle_expired(command)
                        if outcome is None:
                            outcome = self.ledger.reconcile(command, self.native_reconcile)
                    elif kind == "command":
                        outcome = self.ledger.execute(command, self.native_send)
                    elif kind == "query":
                        outcome = self.ledger.reconcile(command, self.native_reconcile)
                    else:
                        outcome = self.ledger.cancel(command)
                        if outcome["status"] == "unknown":
                            outcome = self.ledger.reconcile(command, self.native_reconcile)
                    if outcome.get("evidence") in ("native-echo-classification-held", "local-control-awaiting-application"):
                        continue
                    if outcome.get("evidence") == "qidian-native-action-conflict":
                        raise receiver.ProtocolError("NATIVE_ACTION_MAPPING_CONFLICT")
                    self._require_ready()
                    reply.queue_receipt(command, outcome)
                self._require_ready()
                self.ledger.mark_source(source, fingerprint)
                self._require_ready()
                adapter.ack(token)
                progress["processed"] += 1
            except receiver.CollectorNotReady:
                raise
            except receiver.ProtocolError as exc:
                if str(exc) == "SESSION_RESET_CONTEXT_RETIRED":
                    self._require_ready()
                    self.ledger.mark_source(source, fingerprint, reason="SESSION_RESET_CONTEXT_RETIRED")
                    self._require_ready()
                    adapter.ack(token, reason="SESSION_RESET_CONTEXT_RETIRED")
                    continue
                errors.append("COMMAND_OR_RECEIPT_IDENTITY_CONFLICT")
            except Exception:
                errors.append("COMMAND_OR_RECEIPT_PERSISTENCE_UNAVAILABLE")
        self._require_ready()
        try:
            self.flush_deferred()
        except receiver.CollectorNotReady:
            raise
        except Exception:
            errors.append("DEFERRED_EVENT_PUBLICATION_PENDING")
        for adapter in self.adapters.values():
            for operation in (adapter.flush_publications, adapter.flush_events):
                self._require_ready()
                try:
                    operation(limit=limit)
                except receiver.CollectorNotReady:
                    raise
                except Exception:
                    errors.append("PUBLICATION_PENDING")
        return progress


from . import institution_receiver as receiver  # Keep legacy dependency injection working in either module import order.
