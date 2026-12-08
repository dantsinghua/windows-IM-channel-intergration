class CaptureStaging:
    def _snapshot(self, message_id, source_seq, historical):
        if self._expired(source_seq):
            raise capture.ProtocolError("CAPTURE_SOURCE_EXPIRED")
        account = self._account()
        message = self.store.get_message(message_id)
        if not account or not message or message["account_id"] != account["id"]:
            raise capture.ProtocolError("CAPTURE_NATIVE_ACCOUNT_CHANGED")
        identity = self.store.native_identity(account["id"])
        if (message.get("identity_epoch", 0) != identity.get("epoch", 0)
                or type(source_seq) is not int or source_seq < 1
                or message.get("source") != "chatlog" or not message.get("ext_msg_id")):
            raise capture.ProtocolError("CAPTURE_NATIVE_IDENTITY_UNVERIFIED")
        session = self.store.con.execute("SELECT native_id,kind,name FROM sessions WHERE id=?", (message["session_id"],)).fetchone()
        if (not session or session["kind"] != "group" or session["native_id"] not in self.grant.selected_native_ids
                or message["session_id"] != account["id"] + ":" + session["native_id"]):
            raise capture.ProtocolError("CAPTURE_NATIVE_GROUP_NOT_SELECTED")
        native = session["native_id"]
        peer = capture.peer_for(native)
        cid = capture.capture_id(self.grant, peer, message["ext_msg_id"])
        recalled = bool(message.get("revoked"))
        event = {"event_id": "capture-"+cid, "peer_id": peer, "ext_msg_id": message["ext_msg_id"],
                 "kind": "retract" if recalled else "message", "type": message["type"],
                 "direction": message["dir"], "text": message.get("text") or "", "source_seq": source_seq,
                 "occurred_at": message["ts_ms"] / 1000, "channel": "wechat", "native_account_uid": self.grant.account_uid,
                 "native_message_id": message["id"], "identity_epoch": identity.get("epoch", 0),
                 "session": {"native_id": native, "kind": "group", "name": session["name"] or native},
                 "sender": {"id": message.get("sender_id"), "name": message.get("sender_name")},
                 "historical": bool(historical), "is_recalled": recalled, "attribution": {"status": "unresolved"},
                 "media_state": "ready", "media": [], "attachments": []}
        blobs = {}
        if message["type"] == "image" and not recalled:
            event["media_state"] = "pending"
            if self.media_provider:
                try:
                    facts = self.media_provider({**event, "media": capture.json.loads(message.get("media_json") or "[]")})
                except Exception:
                    self.error = "CAPTURE_MEDIA_UNAVAILABLE"
                    facts = {"media_state": "pending", "media": [], "attachments": []}
                if not isinstance(facts, dict):
                    raise capture.ProtocolError("CAPTURE_MEDIA_PROVIDER_INVALID")
                attachments = []
                for item in facts.get("attachments", []):
                    attachment = {key: item[key] for key in ("name", "sha256", "size", "content_base64", "mime", "quality") if key in item}
                    mime = attachment.get("mime") or capture.mimetypes.guess_type(attachment.get("name", ""))[0]
                    if mime:
                        attachment["mime"] = mime
                    attachments.append(attachment)
                event["attachments"] = attachments
                event["media"] = [{key: item[key] for key in ("kind", "state", "sha256", "size", "mime", "quality") if key in item}
                                  for item in facts.get("media", [])]
                state = facts.get("media_state", "pending")
                event["media_state"] = state if attachments else "pending"
                blobs = dict(facts.get("_media_blobs", {}))
        try:
            capture.make_payload(self.grant, "capture_fact", capture_id=cid, content_revision=1, media_revision=0, event=event)
        except capture.ProtocolError as exc:
            if event["type"] != "image" or recalled:
                raise
            # Invalid attachment bytes must not poison capture of later facts.
            # Keep the verified native metadata waiting for a valid media retry.
            pending = {**event, "media_state": "pending", "media": [], "attachments": []}
            capture.make_payload(self.grant, "capture_fact", capture_id=cid, content_revision=1, media_revision=0, event=pending)
            self.error = str(exc)
            event, blobs = pending, {}
        return cid, event, blobs

    def _stage(self, message_id, source_seq, historical):
        cid, event, blobs = self._snapshot(message_id, source_seq, historical)
        with self.lock, self.store._tx_lock:
            # Media lookup may have yielded to cleanup: recheck before writing.
            if self._expired(source_seq, event["occurred_at"]):
                raise capture.ProtocolError("CAPTURE_SOURCE_EXPIRED")
            self._stage_snapshot(cid, event, blobs, message_id, source_seq, historical)

    def _stage_snapshot(self, cid, event, blobs, message_id, source_seq, historical):
        content_hash = capture.digest({key: event[key] for key in ("kind", "type", "direction", "text", "is_recalled")})
        media_hash = capture.digest({key: event[key] for key in ("media_state", "media", "attachments")})
        with self.db() as db:
            old = db.execute("SELECT * FROM capture_message WHERE id=?", (cid,)).fetchone()
            if old and capture.json.loads(old["event"]).get("expired"):
                raise capture.ProtocolError("CAPTURE_SOURCE_EXPIRED")
            if old and old["content_hash"] == content_hash and old["media_hash"] == media_hash:
                db.execute("UPDATE capture_message SET message_id=?,source_seq=MAX(source_seq,?),checked_at=? WHERE id=?",
                           (message_id, source_seq, self.clock(), cid))
                return
            content_revision = old["content_revision"] + int(old["content_hash"] != content_hash) if old else 1
            media_revision = old["media_revision"] + int(old["media_hash"] != media_hash) if old else int(bool(event["attachments"]))
            op = "capture_media" if old and old["content_hash"] == content_hash else "capture_fact"
            payload = capture.make_payload(self.grant, op, capture_id=cid, content_revision=content_revision,
                                   media_revision=media_revision, event=event)
            packets = [payload]
            for attachment in event["attachments"]:
                if "content_base64" in attachment:
                    continue
                raw = blobs.get(attachment["sha256"])
                if not isinstance(raw, bytes) or len(raw) != attachment["size"] or capture.hashlib.sha256(raw).hexdigest() != attachment["sha256"]:
                    raise capture.ProtocolError("CAPTURE_MEDIA_SPOOL_UNVERIFIED")
                total = (len(raw)+capture.CHUNK_BYTES-1)//capture.CHUNK_BYTES
                for index in range(total):
                    packets.append(capture.make_payload(self.grant, "capture_media_chunk", capture_id=cid,
                        content_revision=content_revision, media_revision=media_revision, sha256=attachment["sha256"],
                        size=len(raw), total=total, index=index,
                        data=capture.base64.b64encode(raw[index*capture.CHUNK_BYTES:(index+1)*capture.CHUNK_BYTES]).decode("ascii")))
            for packet in packets:
                packet_id = "capture-" + capture.digest(packet)
                if self.transport_retention_owner is not None:
                    self.transport_retention_owner.record_packet(db, packet_id, event, int(self.clock() * 1000))
                db.execute("INSERT OR IGNORE INTO capture_outbox(id,capture_id,payload) VALUES(?,?,?)",
                           (packet_id, cid, capture.canonical(packet).decode()))
            db.execute("""INSERT INTO capture_message VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET message_id=excluded.message_id,source_seq=MAX(source_seq,excluded.source_seq),
                    content_revision=excluded.content_revision,media_revision=excluded.media_revision,
                    content_hash=excluded.content_hash,media_hash=excluded.media_hash,event=excluded.event,checked_at=excluded.checked_at""",
                (cid, message_id, event["session"]["native_id"], event["ext_msg_id"], source_seq, int(historical),
                 content_revision, media_revision, content_hash, media_hash, capture.json.dumps(event), self.clock()))

    def _scan(self):
        account = self._account()
        if not account or self.online_guard() is not True:
            return
        with self.db() as db:
            cursor = int(db.execute("SELECT value FROM capture_meta WHERE key='cursor'").fetchone()[0])
        rows = self.store.capture_sources(cursor, 200)
        for row in rows:
            # Do not consume the source while its active identity is changing.
            current_account = self._account()
            if self.online_guard() is not True or not current_account or current_account["id"] != account["id"]:
                return
            rejected = False
            if row["native_uid"] == self.grant.account_uid and not self._expired(row["seq"]):
                value = capture.json.loads(row["payload_json"])
                native = (value.get("session") or {}).get("native_id")
                selected = native in self.grant.selected_native_ids and value.get("type") in ("image", "text")
                if selected and (row["account_id"] != account["id"]
                                 or row["identity_epoch"] != self.store.native_identity(account["id"]).get("epoch", 0)):
                    self._quarantine(row, value, "CAPTURE_NATIVE_SOURCE_RELOCATED")
                    rejected = True
                message = self.store.get_message(row["message_id"]) if selected and not rejected else None
                if selected and not rejected and message is None and value.get("ext_msg_id"):
                    # A confirmed send can have merged the transient native row
                    # into its canonical message after the event was committed.
                    matches = self.store.con.execute("SELECT id FROM messages WHERE account_id=? AND ext_msg_id=?",
                                                     (account["id"], value["ext_msg_id"])).fetchall()
                    current = [self.store.get_message(item["id"]) for item in matches]
                    current = [item for item in current if item is not None]
                    message = current[0] if len(current) == 1 else None
                if selected and not rejected and message is None:
                    self._quarantine(row, value, "CAPTURE_NATIVE_SOURCE_UNAVAILABLE")
                    rejected = True
                if message and message.get("type") in ("text", "image") and message.get("ext_msg_id"):
                    native = message["session_id"].removeprefix(account["id"]+":")
                    if native in self.grant.selected_native_ids:
                        try:
                            self._stage(message["id"], row["seq"], bool(row["historical"]))
                        except capture.ProtocolError as exc:
                            self.error = str(exc)
                            self._quarantine(row, value, str(exc))
                            rejected = True
            # A crash before this checkpoint simply replays the idempotent fact.
            if not rejected:
                with self.db() as db:
                    db.execute("UPDATE capture_meta SET value=? WHERE key='cursor'", (str(row["seq"]),))

    def _quarantine(self, row, message, code):
        with self.lock, self.store._tx_lock:
            if self._expired(row["seq"]):
                with self.db() as db:
                    db.execute("UPDATE capture_meta SET value=? WHERE key='cursor'", (str(row["seq"]),))
                return
            self._quarantine_source(row, message, code)

    def _quarantine_source(self, row, message, code):
        source = dict(row)
        value = capture.json.loads(source["payload_json"])
        message_id = source.get("message_id") or (message["id"] if message else value.get("id"))
        session_id = message.get("session_id", "") if message else (value.get("session") or {}).get("id", "")
        native = session_id.removeprefix(str(source["account_id"])+":")
        ext = message.get("ext_msg_id") if message else value.get("ext_msg_id")
        snapshot = {"source_kind": "native-capture-source-v1", "outbox": source,
                    "message": {key: item for key, item in value.items() if key != "raw_ref"}}
        with self.db() as db:
            db.execute("""INSERT INTO capture_rejected(source_seq,code,message_id,native_id,ext_msg_id,snapshot,state,checked_at)
                VALUES(?,?,?,?,?,?,'pending',?) ON CONFLICT(source_seq) DO UPDATE SET code=excluded.code,
                message_id=excluded.message_id,native_id=excluded.native_id,ext_msg_id=excluded.ext_msg_id,
                snapshot=excluded.snapshot,state='pending',checked_at=excluded.checked_at""",
                (source["seq"], code, message_id, native, ext, capture.json.dumps(snapshot, ensure_ascii=False), self.clock()))
            # Quarantine and its consumed source watermark are one durable write.
            db.execute("UPDATE capture_meta SET value=? WHERE key='cursor'", (str(source["seq"]),))

    def rejected_sources(self, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("CAPTURE_DIAGNOSTIC_LIMIT_INVALID")
        with self.db() as db:
            rows = db.execute("SELECT source_seq,code,message_id,native_id,ext_msg_id,snapshot,state FROM capture_rejected ORDER BY source_seq LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "snapshot": capture.json.loads(row["snapshot"]) if row["snapshot"] else None} for row in rows]

    def _retry_rejected(self):
        with self.db() as db:
            rows = db.execute("SELECT source_seq,message_id,native_id,ext_msg_id,snapshot FROM capture_rejected WHERE state='pending' ORDER BY checked_at,source_seq LIMIT 4").fetchall()
        for row in rows:
            if not row["message_id"] or self._expired(row["source_seq"]):
                continue
            try:
                # The protected snapshot is diagnostic, not authority to bypass
                # current account/epoch checks or fabricate a new native record.
                account = self._account()
                if not account:
                    return
                identity = self.store.native_identity(account["id"])
                matches = self.store.con.execute("SELECT id FROM messages WHERE account_id=? AND session_id=? AND ext_msg_id=? AND identity_epoch=?",
                    (account["id"], account["id"]+":"+row["native_id"], row["ext_msg_id"], identity.get("epoch", 0))).fetchall()
                if len(matches) != 1:
                    raise capture.ProtocolError("CAPTURE_RECOVERY_NATIVE_UNAVAILABLE")
                message_id = matches[0]["id"]
                proof = self.store.con.execute("SELECT MAX(seq) FROM native_capture_source WHERE message_id=? AND native_uid=? AND identity_epoch=?",
                    (message_id, self.grant.account_uid, identity.get("epoch", 0))).fetchone()[0]
                if not proof:
                    raise capture.ProtocolError("CAPTURE_RECOVERY_NATIVE_UNVERIFIED")
                self._stage(message_id, proof, True)
            except (capture.ProtocolError, OSError, ValueError):
                with self.db() as db:
                    db.execute("UPDATE capture_rejected SET checked_at=? WHERE source_seq=?", (self.clock(), row["source_seq"]))
            else:
                with self.db() as db:
                    db.execute("UPDATE capture_rejected SET state='recovered',checked_at=?,recovered_seq=? WHERE source_seq=?", (self.clock(), proof, row["source_seq"]))

    def _backfill(self):
        with self.db() as db:
            pending = db.execute("SELECT native_id,ext_msg_id FROM capture_backfill WHERE state='pending' ORDER BY rowid LIMIT 1").fetchall()
        for item in pending:
            try:
                if self.refresher:
                    self.refresher(self.grant, item["native_id"], item["ext_msg_id"])
                account = self._account()
                if not account:
                    return
                rows = self.store.con.execute("SELECT id FROM messages WHERE account_id=? AND session_id=? AND ext_msg_id=?",
                    (account["id"], account["id"]+":"+item["native_id"], item["ext_msg_id"])).fetchall()
                if len(rows) != 1:
                    raise capture.ProtocolError("CAPTURE_BACKFILL_NATIVE_AMBIGUOUS")
                message_id = rows[0]["id"]
                source = self.store.con.execute("SELECT MAX(seq) FROM native_capture_source WHERE account_id=? AND message_id=? AND native_uid=? AND identity_epoch=?",
                    (account["id"], message_id, self.grant.account_uid, self.store.native_identity(account["id"]).get("epoch", 0))).fetchone()[0]
                if not source:
                    raise capture.ProtocolError("CAPTURE_BACKFILL_SOURCE_MISSING")
                self._stage(message_id, source, True)
                with self.db() as db:
                    db.execute("UPDATE capture_backfill SET state='staged',error=NULL WHERE native_id=? AND ext_msg_id=?", tuple(item))
            except Exception as exc:
                self.error = str(exc) if isinstance(exc, capture.ProtocolError) else type(exc).__name__
                with self.db() as db:
                    # The composite primary key identifies the request. Move its retry behind other queued requests.
                    db.execute("""UPDATE capture_backfill SET error=?, rowid=(SELECT MAX(rowid)+1 FROM capture_backfill)
                                  WHERE native_id=? AND ext_msg_id=? AND state='pending'""", (self.error, *tuple(item)))


from . import capture  # Keep legacy dependency injection working in either module import order.
