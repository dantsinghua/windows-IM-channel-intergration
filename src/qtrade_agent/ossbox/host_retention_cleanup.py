from contextlib import closing, contextmanager


class RetainedReplicaCleanup:
    @staticmethod
    def _wire_deadline(deadline_ms):
        # Store expires only after the exact millisecond boundary; shared uses <=.
        return retention.shared_deadline_seconds(deadline_ms)

    def _scrub_shared(self, deadlines, now_ms, limit):
        counts = dict(scrubbed=0, deferred=0, unverified=0)
        for name in ("publication.sqlite3", "receiver.sqlite3"):
            remaining = limit - counts["scrubbed"]
            if remaining <= 0:
                counts["deferred"] += 1
                return counts, False
            self.validate()
            result = retention.scrub_retained_replicas(path=self.root / name,
                owner_scope=self.owner_scope(name), file_identity=self.record["files"][name]["identity"],
                source_deadlines=deadlines, now=now_ms / 1000, limit=remaining)
            for key in counts:
                counts[key] += result[key]
        return counts, True

    def _register_shared(self, deadlines, now_ms):
        for name in ("publication.sqlite3", "receiver.sqlite3"):
            self.validate()
            retention.register_retained_deadlines(path=self.root / name,
                owner_scope=self.owner_scope(name), file_identity=self.record["files"][name]["identity"],
                source_deadlines=deadlines, now=now_ms / 1000)

    @contextmanager
    def guard(self, event, now_ms):
        with self.lock():
            with self.db() as db:
                deadline, live = self.record_event(db, event, now_ms)
            self._register_shared({"event:" + event["event_id"]: self._wire_deadline(deadline)}, now_ms)
            yield live

    def _command_sources(self, limit):
        for name, table, column in (("publication.sqlite3", "tx_message", "data"),
                                    ("receiver.sqlite3", "rx_command", "command_json")):
            self.validate()
            db = retention.sqlite3.connect((self.root / name).as_uri() + "?mode=ro", uri=True, timeout=5)
            with closing(db):
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='replica_provenance'").fetchone():
                    continue
                rows = db.execute(f"""SELECT m.{column},p.body_digest,p.source FROM {table} m
                    JOIN replica_provenance p ON p.scope=m.scope AND p.row_id=m.rowid
                    WHERE m.scope=? AND p.owner=? AND p.table_name=? AND p.source LIKE 'command:%'
                        AND COALESCE(json_extract(m.{column},'$._replica_expired'),0)=0
                    ORDER BY m.rowid LIMIT ?""", (self.record["files"][name]["scope"],
                        self.record["owner_user_id"], table, limit)).fetchall()
            for raw, fingerprint, source in rows:
                if retention.hashlib.sha256(raw.encode()).hexdigest() != fingerprint:
                    continue
                value = retention.json.loads(raw)
                command = value["payload"] if table == "tx_message" else value
                stamp, expires = command.get("created_at"), command.get("expires_at")
                if (source != "command:" + str(command.get("command_id"))
                        or any(command.get(key, "qidian" if key == "channel" else None) != self.owner_scope(name)[key]
                               for key in ("owner_user_id", "workbench_id", "account_uid", "channel"))
                        or type(stamp) not in (int, float) or type(expires) not in (int, float)
                        or not retention.math.isfinite(stamp) or not retention.math.isfinite(expires) or not 0 < stamp < expires):
                    continue
                # expires_at authenticates the command shape; it only limits
                # execution eligibility, not the local command-data lifetime.
                yield source, round(stamp * 1000)

    @staticmethod
    def _media_reference(row):
        return {key: row[key] for key in ("source", "target_kind", "target_id", "media_id",
            "first_seen_ms", "ready_ms", "sha256", "media_deadline_ms")}

    def _register_media_refs(self, name, refs, now_ms):
        self.validate()
        return retention.register_retained_media_refs(path=self.root / name, owner_scope=self.owner_scope(name),
            file_identity=self.record["files"][name]["identity"], references=refs, now=now_ms / 1000)

    def _source_deadlines(self, db, rows, now_ms):
        deadlines = {}
        for row in rows:
            deadline, _ = self.record_source(db, row["source"], row["source_ts_ms"], row["session_id"],
                                             now_ms, upper=row["deadline_ms"])
            deadlines[row["source"]] = self._wire_deadline(deadline)
        return deadlines

    def cleanup(self, now_ms, limit=200):
        with self.lock():
            self.prepare()
            commands = list(self._command_sources(limit))
            with self.db() as db:
                for source, stamp in commands:
                    self.record_source(db, source, stamp, None, now_ms)
                # Existing legal host bodies retain their original timestamp.
                rows = db.execute("""SELECT body FROM host_event e WHERE
                    COALESCE(json_extract(body,'$._retention_expired'),0)=0 AND NOT EXISTS
                    (SELECT 1 FROM host_retention r WHERE r.source='event:'||e.event_id) LIMIT ?""", (limit,)).fetchall()
                for row in rows:
                    self.record_event(db, retention.json.loads(row["body"]), now_ms)
                saved, rows = retention._retention_page(db,
                    "SELECT value FROM host_meta WHERE key='retention.source_cursor'",
                    "SELECT rowid AS source_rowid,* FROM host_retention", lambda: limit, wrap=" WHERE rowid>0")
                deadlines = self._source_deadlines(db, rows, now_ms)
                next_cursor = rows[-1]["source_rowid"] if rows else None
            self._register_shared(deadlines, now_ms)
            with self.db() as db:
                _, media_rows = retention._retention_page(db,
                    "SELECT value FROM host_meta WHERE key='retention.media_cursor'",
                    "SELECT rowid AS ref_rowid,* FROM host_media_ref", lambda: limit)
                references = []
                for row in media_rows:
                    ref = self._media_reference(row)
                    ref["media_deadline_ms"] = min(ref["media_deadline_ms"],
                        ref["ready_ms"] + self.store.media_retention_days * retention.DAY_MS)
                    db.execute("UPDATE host_media_ref SET media_deadline_ms=? WHERE reference_id=?",
                               (ref["media_deadline_ms"], row["reference_id"]))
                    references.append(ref)
                snapshots = {row["sha256"]: [tuple(r) for r in self.media_refs(db, sha=row["sha256"])]
                             for row in media_rows}
            for name in ("publication.sqlite3", "receiver.sqlite3"):
                self._register_media_refs(name, references, now_ms)

        # Body disposal retains the shared execution-owner locks. Never wait
        # for those locks while holding the host root or a host/Store transaction.
        counts, complete = self._scrub_shared({}, now_ms, limit)

        with self.lock():
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT value FROM host_meta WHERE key='retention.source_cursor'").fetchone()
                unchanged = (current[0] if current else None) == (saved[0] if saved else None)
                if next_cursor is not None:
                    placeholders = ",".join("?" for _ in deadlines)
                    latest = db.execute(f"SELECT * FROM host_retention WHERE source IN ({placeholders})",
                                        tuple(deadlines)).fetchall()
                    current_deadlines = self._source_deadlines(db, latest, now_ms)
                    unchanged = unchanged and current_deadlines == deadlines
                    if unchanged:
                        if saved is None:
                            db.execute("INSERT OR IGNORE INTO host_meta(key,value) VALUES('retention.source_cursor',?)",
                                       (str(next_cursor),))
                        else:
                            db.execute("UPDATE host_meta SET value=? WHERE key='retention.source_cursor' AND value=?",
                                       (str(next_cursor), saved[0]))
                    else:
                        counts["deferred"] += 1
                for table in ("host_event", "host_media"):
                    remaining = limit - counts["scrubbed"]
                    if remaining <= 0:
                        counts["deferred"] += 1
                        break
                    rows = db.execute(f"""SELECT e.event_id FROM {table} e JOIN host_retention r
                        ON r.source='event:'||e.event_id WHERE (r.retired=1 OR r.deadline_ms<?)
                        AND COALESCE(json_extract(e.body,'$._retention_expired'),0)=0 LIMIT ?""", (now_ms, remaining)).fetchall()
                    for row in rows:
                        db.execute(f"UPDATE {table} SET body=? WHERE event_id=?",
                                   (retention.json.dumps({"event_id": row[0], "_retention_expired": True}), row[0]))
                    counts["scrubbed"] += len(rows)
                if complete and not counts["deferred"] and not counts["unverified"]:
                    for sha, snapshot in snapshots.items():
                        current_refs = self.media_refs(db, sha=sha)
                        if [tuple(r) for r in current_refs] != snapshot:
                            counts["deferred"] += 1
                            continue
                        if any(self.media_live(r, now_ms) for r in current_refs):
                            continue
                        if counts["scrubbed"] >= limit:
                            counts["deferred"] += 1
                            break
                        path = self.root / "native-media" / sha
                        if path.exists():
                            # Do not follow a replaced spool directory or file.
                            retention._capture_path_identity(path.parent, directory=True)
                            identity = retention._capture_path_identity(path)
                            if retention.hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                                counts["unverified"] += 1
                                continue
                            if retention._capture_path_identity(path) != identity:
                                counts["deferred"] += 1
                                continue
                            path.unlink()
                            counts["scrubbed"] += 1
                    # Keep original snapshot fields; only the actual expired bytes go.
                    for source in {r["source"] for r in media_rows}:
                        refs = self.media_refs(db, source=source)
                        live_hashes = {r["sha256"] for r in refs if self.media_live(r, now_ms)}
                        known_hashes = {r["sha256"] for r in refs}
                        for table in ("host_event", "host_media"):
                            row = db.execute(f"SELECT body FROM {table} WHERE event_id=?", (source[6:],)).fetchone()
                            if row is None:
                                continue
                            body = retention.json.loads(row[0])
                            changed = False
                            for item in body.get("attachments", []):
                                if item.get("sha256") in known_hashes - live_hashes and "content_base64" in item:
                                    del item["content_base64"]
                                    changed = True
                            if changed:
                                if counts["scrubbed"] >= limit:
                                    counts["deferred"] += 1
                                    break
                                db.execute(f"UPDATE {table} SET body=? WHERE event_id=?",
                                           (retention.json.dumps(body, ensure_ascii=False), source[6:]))
                                counts["scrubbed"] += 1
                    if media_rows and not counts["deferred"] and not counts["unverified"]:
                        db.execute("INSERT INTO host_meta VALUES('retention.media_cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                   (str(media_rows[-1]["ref_rowid"]),))
            return counts


from . import retention  # Keep legacy dependency injection working in either module import order.
