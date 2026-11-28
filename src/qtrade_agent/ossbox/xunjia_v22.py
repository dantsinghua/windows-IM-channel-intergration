"""Current V2.2 collector core. It never starts an IM account or a native sender.

The existing Agent owns this worker and its event hook. The institution collector
supplies the transport; this core owns guarded receiver execution and durable state.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time

from server.file_gateway_transport import publication_network_error, require_collector_ready

log = logging.getLogger('qtrade.ossbox.xunjia_v22')

REPLY_WIRE_KEYS = ('state', 'text', 'source_text', 'source_direction', 'sender_id', 'ts', 'source_ext_msg_id')
REPLY_SOURCE_TEXT_MAX = 4000
_reply_warned = set()


def _reply_warn_once(reason):
    # Reason codes only: quote text and source text must never reach the log.
    if reason not in _reply_warned:
        _reply_warned.add(reason)
        log.warning('Qidian reply omitted from V2.2 event: %s', reason)


def _optional_str(value):
    return value if isinstance(value, str) else None


class XunjiaV22Host:
    def __init__(self, *, store, bus, loop, binding, bridge, port, state_path,
                 legacy_inbox_disabled, media_provider=None):
        if not callable(legacy_inbox_disabled):
            raise ValueError('invalid_collector_execution_policy')
        if not legacy_inbox_disabled():
            raise RuntimeError('legacy_xunjia_inbox_must_be_disabled')
        if getattr(bus, 'supports_xunjia_v22_guard', False) is not True:
            raise RuntimeError('qtrade_v22_native_guard_not_installed')
        if bridge.binding != binding or port.binding != binding:
            raise ValueError('collector_binding_mismatch')
        self.store, self.bus, self.loop = store, bus, loop
        self.binding, self.bridge, self.port = binding, bridge, port
        self.ledger = bridge.ledger
        self.legacy_inbox_disabled = legacy_inbox_disabled
        self.media_provider = media_provider
        self.state_path = Path(state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.retention_owner = None
        self._active = False
        self._intake_ok = True
        self._replay_ready = True
        self.progress = {'stage': 'idle', 'error': None, 'failure_stage': None,
                         'last_native_flush_at': None, 'last_poll_at': None,
                         'last_publication_at': None}
        self._worker = None
        self._wake = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self.port.execution_permission = self.permission
        quiescent = getattr(self.port, 'quiescent', None)
        self.bridge.native_quiescent = quiescent if callable(quiescent) else None
        self.bridge.native_send = self._send
        self.bridge.native_reconcile = self._reconcile
        self.bridge.readiness_guard = self._publication_ready
        for adapter in self.bridge.adapters.values():
            adapter.readiness_guard = self._publication_ready
            adapter.publication_guard = self._source_ready
        identity = json.dumps([binding.owner_user_id, binding.account_uid, binding.workbench_id] + ([self.port.channel] if self.port.channel != 'qidian' else []))
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS host_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS host_event (event_id TEXT PRIMARY KEY, body TEXT NOT NULL,
                    published INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS host_media (event_id TEXT PRIMARY KEY, body TEXT NOT NULL,
                    fingerprint TEXT NOT NULL DEFAULT '', checked_at REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS host_media_chunk (sha256 TEXT NOT NULL, route TEXT NOT NULL,
                    position INTEGER NOT NULL, PRIMARY KEY(sha256,route,position));
                CREATE TABLE IF NOT EXISTS host_native (native_key TEXT PRIMARY KEY, original_id TEXT NOT NULL,
                    text_hash TEXT NOT NULL, revoked INTEGER NOT NULL, outbox_seq INTEGER NOT NULL DEFAULT 0);
            ''')
            old = db.execute("SELECT value FROM host_meta WHERE key='binding'").fetchone()
            if old is not None and old['value'] != identity:
                raise ValueError('collector_state_belongs_to_another_binding')
            db.execute("INSERT OR IGNORE INTO host_meta VALUES('binding',?)", (identity,))
            if db.execute("SELECT 1 FROM host_meta WHERE key='installation_seq'").fetchone() is None:
                bounds = self.store.outbox_seq_bounds() if hasattr(self.store, 'outbox_seq_bounds') else (None, None)
                db.execute("INSERT INTO host_meta VALUES('installation_seq',?)", (str(bounds[1] or 0),))
            db.execute("INSERT OR IGNORE INTO host_meta VALUES('replayed_seq','0')")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.state_path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _retention_guard(self, event):
        if self.retention_owner is None:
            return nullcontext(True)
        return self.retention_owner.guard(event, int(time.time() * 1000))

    def permission(self, command):
        return bool(self._native_ready() and self.ledger.permission(command) is True
                    and all(getattr(adapter, 'receive_ready', lambda: True)() for adapter in getattr(self.bridge, 'adapters', {}).values()))

    def _send(self, command):
        if command.get('business_version') != '2.2':
            return {'status': 'failed', 'evidence': 'collector-requires-business-version-2.2'}
        require_collector_ready(self._publication_ready)
        return self.port.native_send(command)

    def _reconcile(self, command):
        require_collector_ready(self._publication_ready)
        return self.port.native_reconcile(command)

    def get_session_reset_status(self, account_id):
        """Read the shared ledger only for this port's unique bound account."""
        account = self.port._account()
        if (not account or account.get('id') != account_id
                or account.get('channel') != self.port.channel
                or str(account.get('self_uid')) != self.binding.account_uid):
            return None
        current = self.ledger.reset_status()
        epoch = self.ledger.account_epoch()
        if type(epoch) is not int or epoch < 0:
            raise ValueError('session_reset_status_unavailable')
        reset = None
        if current is None:
            if epoch != 0:
                raise ValueError('session_reset_status_unavailable')
        else:
            phases = {'waiting_native', 'barrier_ready', 'complete', 'blocked'}
            if (not isinstance(current, dict) or current.get('phase') not in phases
                    or type(current.get('account_epoch')) is not int
                    or current['account_epoch'] != epoch):
                raise ValueError('session_reset_status_unavailable')
            if current['phase'] == 'complete':
                fingerprint = current.get('snapshot_hash')
                if (not isinstance(current.get('reset_id'), str) or not current['reset_id']
                        or not isinstance(fingerprint, str) or len(fingerprint) != 64
                        or set(fingerprint) - set('0123456789abcdef')
                        or not isinstance(current.get('snapshot'), dict)
                        or current['snapshot'].get('account_epoch') != epoch):
                    raise ValueError('session_reset_status_unavailable')
            reset = {key: current.get(key) for key in
                     ('reset_id', 'phase', 'account_epoch', 'snapshot_hash', 'snapshot', 'code')}
        return {'available': True, 'account_id': account_id,
                'workbench_id': self.binding.workbench_id, 'account_uid': self.binding.account_uid,
                'account_epoch': epoch, 'reset': reset}

    def observe(self, *, event, payload, account_id=None, event_id='', channel=None,
                trace_id=None, now_ms=None, historical=False, source_seq=0):
        if event != 'message' or channel != self.port.channel:
            return
        try:
            # Event payload is already the committed QTrade message snapshot.
            row = dict(payload)
            row['account_id'] = account_id or row.get('account_id')
            row['session_id'] = (row.get('session') or {}).get('id', row.get('session_id'))
            if 'ts_ms' not in row:
                row['ts_ms'] = datetime.fromisoformat(row['ts'].replace('Z', '+00:00')).timestamp() * 1000
            bound = self.port._account()
            if not bound or row['account_id'] != bound['id']:
                return
            if not source_seq and event_id and hasattr(self.store, 'con'):
                position = self.store.con.execute("SELECT seq FROM events_outbox WHERE target='ws' AND event_id=?", (event_id,)).fetchone()
                source_seq = position['seq'] if position else 0
            identity = getattr(self.store, 'native_identity', lambda _: {})(bound['id'])
            if identity and (not source_seq or source_seq <= identity.get('outbox_seq', 0)):
                return
            row['source_seq'] = source_seq
            row['native_account_uid'] = payload.get('native_account_uid', str(bound['self_uid']))
            row['identity_epoch'] = payload.get('identity_epoch', identity.get('epoch', 0))
            lookup = getattr(self.store, 'get_message', None)
            if callable(lookup):
                message = lookup(row.get('id')) if row.get('id') else None
                if (message is None or message.get('identity_epoch', 0) != identity.get('epoch', 0)
                        or message.get('ext_msg_id') != row.get('ext_msg_id')
                        or message.get('dir') != row.get('dir') or message.get('session_id') != row.get('session_id')):
                    return
            data = self.port.normalize_native_message(row, live=not historical)
            if self.port.channel == 'qidian':
                data['reply'] = self._wire_reply(payload, row, bound)
            native_key = json.dumps([data['peer_id'], data['direction'], data['ext_msg_id']])
            text_hash = hashlib.sha256(data['text'].encode()).hexdigest()
            revoked = int(bool(row.get('revoked')))
            if not source_seq and event_id and hasattr(self.store, 'con'):
                position = self.store.con.execute("SELECT seq FROM events_outbox WHERE target='ws' AND event_id=?", (event_id,)).fetchone()
                source_seq = position['seq'] if position else 0
            with self._lock, self._retention_guard(data) as live, self._db() as db:
                if not live:
                    return
                previous = db.execute('SELECT * FROM host_native WHERE native_key=?', (native_key,)).fetchone()
                if previous and source_seq and source_seq <= previous['outbox_seq']:
                    return
                if previous and previous['text_hash'] == text_hash and previous['revoked'] == revoked:
                    db.execute('UPDATE host_native SET outbox_seq=MAX(outbox_seq,?) WHERE native_key=?', (source_seq, native_key))
                    return
                original = previous['original_id'] if previous else data['event_id']
                if revoked or previous:
                    kind = 'retract' if revoked else 'edit'
                    data.update(kind=kind, target_event_id=original)
                    data['event_id'] = 'qtrade-' + hashlib.sha256(json.dumps(
                        [original, kind, event_id or text_hash], separators=(',', ':')).encode()).hexdigest()
                # This barrier is synchronous and local: never queue network work first.
                if data['direction'] == 'in' and not data['historical']:
                    self.ledger.begin_inbound(data['event_id'], data['peer_id'])
                elif data['direction'] == 'out':
                    self.ledger.stage_out(data, self.bridge.echo_wait_seconds)
                db.execute('INSERT OR IGNORE INTO host_event(event_id,body) VALUES(?,?)',
                    (data['event_id'], json.dumps(data, ensure_ascii=False)))
                db.execute('INSERT INTO host_native VALUES(?,?,?,?,?) ON CONFLICT(native_key) DO UPDATE SET text_hash=excluded.text_hash,revoked=excluded.revoked,outbox_seq=excluded.outbox_seq',
                    (native_key, original, text_hash, revoked, source_seq))
            if self.loop.is_running():
                self.loop.call_soon_threadsafe(self._wake.set)
        except Exception:
            self._intake_ok = False
            log.error('V2.2 native intake failed; automatic native sending blocked')
            raise

    def _wire_reply(self, payload, row, bound):
        """Wire form of a Qidian event's quote (06 2.9.5, R6-117); None on any anomaly, never raises.

        The result is not part of text_hash, native_key or event_id.
        """
        try:
            reply = payload.get('reply')
            if reply is None:
                return None
            if not isinstance(reply, dict):
                _reply_warn_once('not_object')
                return None
            state = reply.get('state')
            if state not in ('ok', 'unparsed'):
                _reply_warn_once('bad_state')
                return None
            wire = dict.fromkeys(REPLY_WIRE_KEYS)
            wire['state'] = state
            if state == 'unparsed':
                return wire
            sender = reply.get('sender')
            wire.update(text=_optional_str(reply.get('text')),
                        sender_id=_optional_str(sender.get('id')) if isinstance(sender, dict) else None,
                        ts=_optional_str(reply.get('ts')),
                        source_ext_msg_id=_optional_str(reply.get('source_ext_msg_id')))
            source = self._reply_source(reply.get('resolved_message_id'), row)
            if source is not None:
                text = source.get('text')
                wire['source_text'] = text[:REPLY_SOURCE_TEXT_MAX] if isinstance(text, str) and text else None
                wire['source_direction'] = source['dir']
            elif wire['sender_id'] is not None:
                wire['source_direction'] = 'out' if wire['sender_id'] == str(bound['self_uid']) else 'in'
            return wire
        except Exception as exc:
            _reply_warn_once('error:' + type(exc).__name__)
            return None

    def _reply_source(self, resolved_message_id, row):
        """The quoted message row, only via resolved_message_id within the event's account/session/epoch."""
        if not isinstance(resolved_message_id, str) or not resolved_message_id:
            return None
        lookup = getattr(self.store, 'get_message', None)
        if not callable(lookup):
            return None
        source = lookup(resolved_message_id)
        if (not isinstance(source, dict) or source.get('account_id') != row['account_id']
                or source.get('session_id') != row['session_id']
                or source.get('identity_epoch', 0) != row['identity_epoch']
                or source.get('dir') not in ('in', 'out')):
            return None
        return source

    def _replay(self):
        if not hasattr(self.store, 'con'):
            return
        with self._db() as db:
            cursor = int(db.execute("SELECT value FROM host_meta WHERE key='replayed_seq'").fetchone()['value'])
            installed = int(db.execute("SELECT value FROM host_meta WHERE key='installation_seq'").fetchone()['value'])
        self._replay_ready = False
        rows = self.store.con.execute("SELECT seq,event_id,event,account_id,channel,payload_json,ts_ms FROM events_outbox WHERE target='ws' AND seq>? ORDER BY seq LIMIT 200", (cursor,)).fetchall()
        for row in rows:
            self.observe(event=row['event'], payload=json.loads(row['payload_json']), account_id=row['account_id'],
                channel=row['channel'], event_id=row['event_id'], now_ms=row['ts_ms'], historical=row['seq'] <= installed, source_seq=row['seq'])
            with self._db() as db:
                db.execute("UPDATE host_meta SET value=? WHERE key='replayed_seq'", (str(row['seq']),))
        position = rows[-1]['seq'] if rows else cursor
        self._replay_ready = self.store.con.execute(
            "SELECT 1 FROM events_outbox WHERE target='ws' AND seq>? LIMIT 1", (position,)).fetchone() is None

    def _bound_media_id(self, event, position, source, enhanced):
        # Older hosts projected the current message's locally assigned MediaStore
        # id. Prove that association from the native message, never from an id
        # alone. The media bytes/row may have expired; that is still pending.
        lookup = getattr(self.store, 'get_message', None)
        if not callable(lookup) or type(enhanced.get('media_id')) is not int or enhanced['media_id'] <= 0:
            return False
        row = lookup(event.get('native_message_id'))
        account = self.port._account()
        if not isinstance(row, dict) or not account:
            return False
        if (row.get('id') != event.get('native_message_id')
                or row.get('account_id') != account['id']
                or str(account.get('self_uid')) != self.binding.account_uid
                or row.get('ext_msg_id') != event.get('ext_msg_id')
                or row.get('channel') != event.get('channel')
                or row.get('identity_epoch', 0) != event.get('identity_epoch')
                or row.get('dir') != event.get('direction')
                or row.get('session_id') != event.get('session', {}).get('id')
                or row.get('type') != event.get('type')
                or row.get('text') != event.get('text')
                or type(row.get('ts_ms')) not in (int, float)
                or row['ts_ms'] / 1000 != event.get('occurred_at')):
            return False
        try:
            media = json.loads(row['media_json'])
        except (KeyError, TypeError, ValueError):
            return False
        if not isinstance(media, list) or len(media) != len(event['media']):
            return False
        current = media[position]
        return (isinstance(current, dict)
                and type(current.get('media_id')) is int
                and current['media_id'] == enhanced['media_id']
                and all(current.get(k) == v for k, v in source.items() if k != 'state'))

    def _canonical_out(self, data):
        from relay.protocol import digest, ProtocolError
        frozen = self.ledger.frozen_out(data['event_id'])
        original = {k: v for k, v in frozen.items() if k != 'source_command_id'}
        supplied = {k: v for k, v in data.items() if k != 'source_command_id'}
        if supplied == original:
            return original
        derived = {'media', 'media_state', 'media_manifest_id'}
        manifest = 'native-media-' + digest([self.binding.account_uid, self.port.channel, data['event_id']])
        if (supplied.get('media_manifest_id') != manifest
                or supplied.get('media_state') not in ('pending', 'ready', 'chunked')
                or {k: v for k, v in supplied.items() if k not in derived}
                != {k: v for k, v in original.items() if k not in derived}):
            raise ProtocolError('NATIVE_HOST_FACT_CONFLICT')
        before, after = original.get('media'), supplied.get('media')
        if not isinstance(before, list) or not before or not isinstance(after, list) or len(before) != len(after):
            raise ProtocolError('NATIVE_HOST_MEDIA_REFERENCE_CONFLICT')
        for position, (source, enhanced) in enumerate(zip(before, after)):
            # Only the provider's derived state/hash/size may be added. Existing
            # hashes, sizes and every native reference remain immutable.
            if (not isinstance(source, dict) or not isinstance(enhanced, dict)
                    or any(enhanced.get(k) != v for k, v in source.items() if k != 'state')
                    or set(enhanced) - set(source) - {'state', 'sha256', 'size', 'media_id'}):
                raise ProtocolError('NATIVE_HOST_MEDIA_REFERENCE_CONFLICT')
            if ('media_id' in enhanced and 'media_id' not in source
                    and not self._bound_media_id(original, position, source, enhanced)):
                raise ProtocolError('NATIVE_HOST_MEDIA_REFERENCE_CONFLICT')
        return original

    def _flush_out(self, data):
        from relay.protocol import digest
        canonical = self._canonical_out(data)
        with self._lock, self._retention_guard(canonical) as live, self._db() as db:
            if not live:
                return
            if canonical.get('media'):
                media = dict(data)
                media['media_manifest_id'] = 'native-media-' + digest(
                    [self.binding.account_uid, self.port.channel, canonical['event_id']])
                db.execute('INSERT OR IGNORE INTO host_media(event_id,body) VALUES(?,?)',
                           (canonical['event_id'], json.dumps(media, ensure_ascii=False)))
            # Recover a proven legacy enhancement without touching receiver facts
            # or any published/ACK state. The media work is durable separately.
            db.execute('UPDATE host_event SET body=? WHERE event_id=?',
                       (json.dumps(canonical, ensure_ascii=False), canonical['event_id']))
        self.bridge.publish_native(canonical, historical=canonical.get('historical', False))
        with self._db() as db:
            db.execute('UPDATE host_event SET published=1 WHERE event_id=?', (canonical['event_id'],))

    def _flush_native(self):
        if not self._intake_ok or not self.legacy_inbox_disabled() or self.port._account() is None:
            return
        self._replay()
        if not self._replay_ready:
            return
        if self.retention_owner is not None:
            self.retention_owner.cleanup(int(time.time() * 1000))
        with self._db() as db:
            rows = db.execute("SELECT event_id,body FROM host_event WHERE published=0 "
                "AND COALESCE(json_extract(body,'$._retention_expired'),0)=0 ORDER BY rowid LIMIT 200").fetchall()
        for row in rows:
            data = json.loads(row['body'])
            account = self.port._account()
            identity = getattr(self.store, 'native_identity', lambda _: {})(account['id']) if account else {}
            if (data.get('native_account_uid') != self.binding.account_uid
                    or data.get('identity_epoch') != identity.get('epoch', 0)
                    or data.get('channel') != self.port.channel):
                # Preserve unverifiable pre-upgrade work without replaying it as a new login.
                self._intake_ok = False
                log.error('Native pending identity is unverified; automatic sending blocked')
                return
            if data.get('direction') == 'out':
                self._flush_out(data)
                continue
            facts = None
            if data.get('media') and callable(self.media_provider):
                facts = self._prepare_media(data)
                if facts is None:
                    continue
            with self._retention_guard(data) as live:
                if not live:
                    continue
                if facts is not None:
                    from relay.protocol import digest
                    if data.get('media_manifest_id'):
                        # A failed first publication already froze this snapshot.
                        # Refill bytes only; pending/ready transitions use native_media.
                        if self.retention_owner is not None:
                            with self.retention_owner.db() as db:
                                refs = self.retention_owner.media_refs(db, source='event:' + data['event_id'])
                            required = {r['sha256'] for r in refs if r['target_kind'] == 'event'}
                            available = {item['sha256']: item for item in facts.get('attachments', [])}
                            for item in data.get('attachments', []):
                                fresh = available.get(item['sha256'], {})
                                if item['sha256'] in required and 'content_base64' in fresh:
                                    item['content_base64'] = fresh['content_base64']
                            if not required <= {item['sha256'] for item in data.get('attachments', []) if 'content_base64' in item}:
                                continue
                    else:
                        data.update(facts)
                        data['media_manifest_id'] = 'native-media-' + digest([self.binding.account_uid, self.port.channel, data['event_id']])
                    with self._db() as db:
                        db.execute('INSERT OR IGNORE INTO host_media(event_id,body) VALUES(?,?)',
                                   (data['event_id'], json.dumps(data, ensure_ascii=False)))
                        db.execute('UPDATE host_event SET body=? WHERE event_id=?',
                                   (json.dumps(data, ensure_ascii=False), data['event_id']))
            # Shared body/execution locks must never be acquired under the host lock.
            if facts is not None:
                self._restore_inline_event(data, facts)
                self._network_publication(self._publish_media_chunks, data)
            self.bridge.publish_native(data, historical=data.get('historical', False))
            with self._retention_guard(data) as live:
                with self._db() as db:
                    db.execute('UPDATE host_event SET published=1 WHERE event_id=?', (row['event_id'],))
        self._network_publication(self._flush_media)

    def _network_publication(self, operation, *args):
        try:
            return operation(*args)
        except Exception as exc:
            if not publication_network_error(exc):
                raise
            self._media_publication_pending = True

    def _prepare_media(self, event):
        owner = self.retention_owner
        before = owner.media_generations(event) if owner else None
        facts = self.media_provider(event)
        with self._retention_guard(event) as live:
            if not live:
                return None
            if owner:
                if before != owner.media_generations(event):
                    return None
                import base64
                from relay.gateway_paths import CHUNK_BYTES, MAX_FILE_BYTES
                # Validate bytes before registering them or touching a spool.
                for item in facts.get('attachments', []):
                    sha = item['sha256']
                    if (not isinstance(sha, str) or len(sha) != 64 or set(sha) - set('0123456789abcdef')
                            or type(item.get('size')) is not int or not 0 < item['size'] <= MAX_FILE_BYTES):
                        raise ValueError('NATIVE_MEDIA_SOURCE_INVALID')
                    raw = (base64.b64decode(item['content_base64'], validate=True)
                           if 'content_base64' in item else facts.get('_media_blobs', {}).get(sha))
                    if raw is not None and (hashlib.sha256(raw).hexdigest() != sha or len(raw) != item['size']):
                        raise ValueError('NATIVE_MEDIA_HASH_MISMATCH')
                    path = self.state_path.parent / 'native-media' / sha
                    if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                        raise ValueError('NATIVE_MEDIA_SPOOL_CORRUPT')
                inline = [item for item in facts.get('attachments', []) if 'content_base64' in item]
                with self._db() as db:
                    original = db.execute('SELECT published,body FROM host_event WHERE event_id=?', (event['event_id'],)).fetchone()
                if original and json.loads(original['body']).get('media_manifest_id'):
                    original_hashes = {item['sha256'] for item in json.loads(original['body']).get('attachments', [])}
                    inline = [item for item in inline if item['sha256'] in original_hashes]
                if inline and owner.register_media(event, inline, 'event', event['event_id'], int(time.time() * 1000)) is None:
                    return None
                for item in facts.get('attachments', []):
                    if 'content_base64' in item:
                        continue
                    for position in range((item['size'] + CHUNK_BYTES - 1) // CHUNK_BYTES):
                        if owner.register_media(event, [item], 'manifest', 'media-' + item['sha256'] + '-' + str(position),
                                                int(time.time() * 1000)) is None:
                            return None
            return self._store_media_facts(event, facts)

    def _store_media_facts(self, event, facts):
        blobs = facts.pop('_media_blobs', {})
        root = self.state_path.parent / 'native-media'
        for sha, raw in blobs.items():
            if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != sha:
                raise ValueError('NATIVE_MEDIA_HASH_MISMATCH')
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = root / sha
            if path.exists():
                if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                    raise ValueError('NATIVE_MEDIA_SPOOL_CORRUPT')
            else:
                temporary = root / (sha + '.pending')
                with temporary.open('wb') as out:
                    out.write(raw); out.flush()
                    import os
                    os.fsync(out.fileno())
                temporary.replace(path)
                path.chmod(0o600)
                directory_fd = os.open(root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        # Spool existence is not a new acquisition or authority to extend a TTL.
        previous = event.get('attachments', [])
        if facts.get('media_state') == 'pending' and previous and len(previous) == len(event.get('media', [])):
            valid = True
            if self.retention_owner is not None:
                with self.retention_owner.db() as db:
                    refs = self.retention_owner.media_refs(db, source='event:' + event['event_id'])
                live_hashes = {r['sha256'] for r in refs if self.retention_owner.media_live(r, int(time.time() * 1000))}
                valid = all(item.get('sha256') in live_hashes for item in previous)
            for item in previous:
                if item.get('content_base64'):
                    continue
                sha = item.get('sha256', '')
                path = root / sha if len(sha) == 64 and not set(sha) - set('0123456789abcdef') else None
                if path is None or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                    valid = False; break
            if valid:
                facts = {'attachments': previous, 'media': event['media'],
                         'media_state': 'chunked' if any('content_base64' not in a for a in previous) else 'ready'}
        return facts

    def _publish_media_chunks(self, event):
        import base64
        from relay.gateway_paths import CONTRACT, CHUNK_BYTES, MAX_FILE_BYTES
        for item in event.get('attachments', []):
            if 'content_base64' in item:
                continue
            sha, size = item.get('sha256'), item.get('size')
            if (not isinstance(sha, str) or len(sha) != 64 or set(sha) - set('0123456789abcdef')
                    or type(size) is not int or not 0 < size <= MAX_FILE_BYTES):
                raise ValueError('NATIVE_MEDIA_SOURCE_INVALID')
            path = self.state_path.parent / 'native-media' / sha
            if not path.is_file() or path.stat().st_size != size or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                raise ValueError('NATIVE_MEDIA_SOURCE_LOST')
            count = (size + CHUNK_BYTES - 1) // CHUNK_BYTES
            for route, adapter in self.bridge.adapters.items():
                with path.open('rb') as source:
                    for position in range(count):
                        raw = source.read(CHUNK_BYTES)
                        with self._db() as db:
                            sent = db.execute('SELECT 1 FROM host_media_chunk WHERE sha256=? AND route=? AND position=?',
                                              (sha, route, position)).fetchone()
                        if sent and self.retention_owner is None:
                            continue
                        payload = {'contract': CONTRACT, 'op': 'media_chunk', 'sha256': sha,
                            'size': size, 'position': position, 'chunks': count, 'data': base64.b64encode(raw).decode('ascii')}
                        self._publish_media_manifest(adapter, event, payload, 'media-' + sha + '-' + str(position), [item])
                        with self._db() as db:
                            db.execute('INSERT OR IGNORE INTO host_media_chunk VALUES(?,?,?)', (sha, route, position))

    def _publish_media_manifest(self, adapter, event, payload, identity, attachments):
        if self.retention_owner is None:
            return adapter.publish_manifest(payload, message_id=identity)
        with self._retention_guard(event) as live:
            if not live:
                return
            refs = self.retention_owner.register_media(event, attachments, 'manifest', identity, int(time.time() * 1000))
            if refs is None:
                return
            if not attachments:
                with self.retention_owner.db() as db:
                    row = db.execute('SELECT * FROM host_retention WHERE source=?', ('event:' + event['event_id'],)).fetchone()
                    deadline, _ = self.retention_owner.record_source(db, 'manifest:' + identity,
                        row['source_ts_ms'], row['session_id'], int(time.time() * 1000), upper=row['deadline_ms'])
                self.retention_owner._register_shared({'manifest:' + identity: self.retention_owner._wire_deadline(deadline)},
                                                       int(time.time() * 1000))
        from relay.protocol import envelope
        from relay.gateway_paths import HISTORY_SECONDS
        now = adapter.clock()
        data = envelope(adapter.binding, 'manifest', payload, message_id=identity,
                        created_at=now, expires_at=now + HISTORY_SECONDS)
        with adapter.store.db() as db:
            old = db.execute('SELECT blob FROM tx_packet WHERE scope=? AND id=?', (adapter.store.scope, identity)).fetchone()
            restoring = adapter.store.media_restore_needed(db, identity, data)
        if old is not None:
            if restoring and refs:
                adapter.store.packet(identity, data, adapter.codec, retained_media_refs=refs)
            return identity
        return adapter.publish_manifest(payload, message_id=identity, retained_media_refs=refs)

    def _restore_inline_event(self, event, facts):
        """Fill only the original attachment bytes; SDK verifies original hash/proof."""
        if self.retention_owner is None:
            return
        available = {item['sha256']: item for item in facts.get('attachments', [])}
        with self._db() as db:
            row = db.execute('SELECT body FROM host_event WHERE event_id=?', (event['event_id'],)).fetchone()
        if row is None:
            return
        original = json.loads(row[0])
        inline = []
        for item in original.get('attachments', []):
            fresh = available.get(item['sha256'], {})
            if 'content_base64' in fresh:
                item['content_base64'] = fresh['content_base64']
                inline.append(item)
        if not inline:
            return
        from relay.protocol import digest
        # Deferred outgoing facts have no tx_event until their existing fence resolves.
        # Refill the authenticated original fact, without publishing or changing state.
        with self.ledger._db() as db:
            deferred = db.execute('''SELECT d.data,o.fingerprint FROM rx_deferred d
                JOIN rx_replica_owner o ON o.scope=d.scope AND o.event_id=d.event_id
                WHERE d.scope=? AND d.event_id=?''', (self.ledger.scope, event['event_id'])).fetchone()
        if deferred:
            value = json.loads(deferred['data'])
            for item in value.get('attachments', []):
                fresh = available.get(item['sha256'], {})
                if 'content_base64' in fresh:
                    item['content_base64'] = fresh['content_base64']
            if (value != json.loads(deferred['data'])
                    and digest({k: v for k, v in value.items() if k != 'source_command_id'}) == deferred['fingerprint']):
                self.ledger.stage_out(value, self.bridge.echo_wait_seconds)
        for adapter in self.bridge.adapters.values():
            with adapter.store.db() as db:
                saved = db.execute('SELECT data,original_hash FROM tx_event WHERE scope=? AND id=?',
                                   (adapter.store.scope, event['event_id'])).fetchone()
                packet = db.execute('SELECT blob FROM tx_packet WHERE scope=? AND id=?',
                                    (adapter.store.scope, 'event-' + event['event_id'])).fetchone()
            if saved is None or packet is None:
                continue
            payload = json.loads(saved['data'])
            for item in payload.get('attachments', []):
                fresh = available.get(item['sha256'], {})
                if 'content_base64' in fresh:
                    item['content_base64'] = fresh['content_base64']
            if digest({k: v for k, v in payload.items() if k != 'source_seq'}) != saved['original_hash']:
                continue
            with self._retention_guard(event) as live:
                if not live:
                    continue
                refs = self.retention_owner.register_media(event, inline, 'event', event['event_id'], int(time.time() * 1000))
            if refs:
                data = adapter._event_envelope(payload)
                with adapter.store.db() as db:
                    restoring = adapter.store.media_restore_needed(db, 'event-' + event['event_id'], data)
                if restoring:
                    adapter.store.packet('event-' + event['event_id'], data, adapter.codec, retained_media_refs=refs)
                with self._retention_guard(event) as live:
                    if live:
                        with self._db() as db:
                            db.execute('UPDATE host_event SET body=? WHERE event_id=? AND body=?',
                                       (json.dumps(original, ensure_ascii=False), event['event_id'], row[0]))

    def _flush_media(self):
        if self.retention_owner is not None:
            self.retention_owner.cleanup(int(time.time() * 1000))
        if not callable(self.media_provider):
            return
        from relay.protocol import digest
        # Upgrade completed hosts whose old implementation deleted the ready queue.
        # Persist the scan position so a large retained journal is visited fairly.
        if self.retention_owner is not None:
            with self.retention_owner.lock(), self._db() as db:
                cursor = db.execute("SELECT value FROM host_meta WHERE key='media.observe_cursor'").fetchone()
                position = int(cursor[0]) if cursor else 0
                query = """SELECT rowid AS event_rowid,event_id,body FROM host_event WHERE rowid>?
                    AND published=1 AND COALESCE(json_extract(body,'$._retention_expired'),0)=0
                    AND json_array_length(body,'$.media')>0 ORDER BY rowid LIMIT 20"""
                observed = db.execute(query, (position,)).fetchall()
                if not observed and position:
                    observed = db.execute(query, (0,)).fetchall()
                for row in observed:
                    event = json.loads(row['body'])
                    if not event.get('media_manifest_id'):
                        continue
                    payload = self._media_payload(event, {key: event[key] for key in ('attachments', 'media', 'media_state')})
                    db.execute('INSERT OR IGNORE INTO host_media(event_id,body,fingerprint) VALUES(?,?,?)',
                               (row['event_id'], row['body'], digest(payload)))
                if observed:
                    db.execute("INSERT INTO host_meta VALUES('media.observe_cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               (str(observed[-1]['event_rowid']),))
        with self._db() as db:
            if self.retention_owner is None:
                pending = db.execute("SELECT * FROM host_media WHERE COALESCE(json_extract(body,'$._retention_expired'),0)=0 "
                    "ORDER BY checked_at,rowid LIMIT 20").fetchall()
            else:
                cursor = db.execute("SELECT value FROM host_meta WHERE key='media.poll_cursor'").fetchone()
                position = int(cursor[0]) if cursor else 0
                query = """SELECT rowid AS media_rowid,* FROM host_media WHERE rowid>?
                    AND COALESCE(json_extract(body,'$._retention_expired'),0)=0 ORDER BY rowid LIMIT 20"""
                pending = db.execute(query, (position,)).fetchall()
                if not pending and position:
                    pending = db.execute(query, (0,)).fetchall()
                if pending:
                    db.execute("INSERT INTO host_meta VALUES('media.poll_cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               (str(pending[-1]['media_rowid']),))
        for row in pending:
            event = json.loads(row['body'])
            with self._db() as db:
                db.execute('UPDATE host_media SET checked_at=? WHERE event_id=?', (time.time(), row['event_id']))
            facts = self._prepare_media(event)
            if facts is None:
                continue
            self._restore_inline_event(event, facts)
            completed = bool(self.retention_owner is not None and row['fingerprint']
                             and event.get('media_state') in ('ready', 'chunked'))
            if completed:
                # Restore the retained immutable snapshot, never today's canonical projection.
                available = {item['sha256']: item for item in facts.get('attachments', [])}
                restored = json.loads(row['body'])
                for item in restored.get('attachments', []):
                    fresh = available.get(item['sha256'], {})
                    if 'content_base64' in fresh:
                        item['content_base64'] = fresh['content_base64']
                facts = {key: restored[key] for key in ('attachments', 'media', 'media_state')}
                if digest(self._media_payload(event, facts)) != row['fingerprint']:
                    continue
                with self.retention_owner.db() as db:
                    refs = self.retention_owner.media_refs(db, source='event:' + event['event_id'])
                live = {r['sha256'] for r in refs if self.retention_owner.media_live(r, int(time.time() * 1000))}
                if not {item['sha256'] for item in facts['attachments']} <= live:
                    continue
            with self._retention_guard(event) as live:
                if not live:
                    continue
            self._publish_media_chunks({**event, **facts})
            payload = self._media_payload(event, facts)
            fingerprint = digest(payload)
            if fingerprint != row['fingerprint'] or completed:
                inline = [item for item in facts.get('attachments', []) if 'content_base64' in item]
                for adapter in self.bridge.adapters.values():
                    self._publish_media_manifest(adapter, event, payload, event['media_manifest_id'] + '-' + fingerprint, inline)
            with self._retention_guard(event) as live:
                if not live:
                    continue
                with self._db() as db:
                    if self.retention_owner is None and facts.get('media_state') in ('ready', 'chunked'):
                        db.execute('DELETE FROM host_media WHERE event_id=?', (row['event_id'],))
                    else:
                        db.execute('UPDATE host_media SET fingerprint=?,checked_at=?,body=? WHERE event_id=?',
                                   (fingerprint, time.time(), json.dumps({**event, **facts}, ensure_ascii=False), row['event_id']))

    def _media_payload(self, event, facts):
        from relay.gateway_paths import CONTRACT
        return {"contract": CONTRACT, "op": "native_media", "event_id": event['event_id'],
                "ext_msg_id": event['ext_msg_id'], "peer_id": event['peer_id'],
                "channel": self.port.channel, "media_manifest_id": event['media_manifest_id'], **facts}

    async def run_once(self):
        async with self._tick_lock:
            # Cancelling the waiter cannot stop a thread. Retain tick ownership
            # until the admitted work has actually returned, including on error.
            tick = asyncio.create_task(self._run_tick())
            cancelled = False
            try:
                while True:
                    try:
                        return await asyncio.shield(tick)
                    except asyncio.CancelledError:
                        cancelled = True
                        if tick.done():
                            return tick.result()
            finally:
                if cancelled:
                    raise asyncio.CancelledError

    def _source_ready(self):
        # Immutable source publication can run without the business worker.
        # Receipt, reset, ACK and receiver work additionally require _active.
        return bool(self._intake_ok and self._replay_ready
                    and self.legacy_inbox_disabled() and self.port._account() is not None)

    def _native_ready(self):
        return bool(self._active and self._source_ready())

    def _publication_ready(self):
        if not self._native_ready():
            return False
        # A completed upload is not required here, but every retained native
        # fact must have reached the guarded local journal before downlink work.
        with self._db() as db:
            return db.execute("SELECT 1 FROM host_event WHERE published=0 "
                "AND COALESCE(json_extract(body,'$._retention_expired'),0)=0 LIMIT 1").fetchone() is None

    def _retry_publications(self):
        # Retry durable output without entering receiver execution/reset/manifest
        # handling. A prior uploaded failure must not pin receive-only forever.
        errors = []
        for adapter in self.bridge.adapters.values():
            for operation in (adapter.flush_events, adapter.flush_publications):
                # A queued receipt/reset ACK is still output. Recheck at the
                # worker boundary, including between two publication methods.
                if not self._publication_ready():
                    return
                try:
                    operation(limit=50)
                except Exception as exc:
                    if not publication_network_error(exc):
                        raise
                    errors.append('NATIVE_PUBLICATION_PENDING')
        self.bridge.last_publication_errors = errors

    def _downlink_once(self):
        # Resolve the real bound account/epoch again inside the admitted worker.
        # Account loss is a receive-only condition, never a failed-command receipt.
        if not self._publication_ready():
            result = self.bridge.receive_only()
            result['errors'].append('NATIVE_INTAKE_NOT_READY')
            return result
        return self.bridge.run_once()

    async def _run_tick(self):
        self.progress['stage'] = 'native_publication'
        self.progress['error'] = None
        self.progress['failure_stage'] = None
        self._media_publication_pending = False
        receive_only = False
        try:
            await asyncio.to_thread(self._flush_native)
            publication_failed = bool(self.bridge.last_publication_errors)
            if self._publication_ready():
                await asyncio.to_thread(self._retry_publications)
            else:
                receive_only = True
                self.progress['error'] = 'NATIVE_INTAKE_NOT_READY'
            if publication_failed or self.bridge.last_publication_errors or self._media_publication_pending:
                self.progress['error'] = 'NATIVE_PUBLICATION_PENDING'
            elif not receive_only:
                self.progress['last_native_flush_at'] = time.time()
        except Exception:
            receive_only = True
            self.progress['error'] = 'NATIVE_INTAKE_NOT_READY'
        if not self._intake_ok or not self._replay_ready or not self.legacy_inbox_disabled():
            receive_only = True
            self.progress['error'] = self.progress['error'] or 'NATIVE_INTAKE_NOT_READY'
        receive_only = receive_only or not self._active
        if not receive_only:
            try:
                receive_only = not self._publication_ready()
            except Exception:
                receive_only = True
            if receive_only:
                self.progress['error'] = 'NATIVE_INTAKE_NOT_READY'
        if self.progress['error']:
            self.progress['failure_stage'] = 'native_publication'
        self.progress['stage'] = 'receive_only' if receive_only else 'downlink'
        try:
            if receive_only:
                result = await asyncio.to_thread(self.bridge.receive_only)
            else:
                result = await asyncio.to_thread(self._downlink_once)
        except Exception:
            self.progress['error'] = self.progress['error'] or 'DOWNLINK_PROGRESS_PENDING'
            self.progress['failure_stage'] = self.progress['failure_stage'] or 'downlink'
            self.progress['stage'] = 'receive_only' if receive_only else 'degraded'
            raise
        self.progress['last_poll_at'] = self.bridge.last_poll_at
        uploaded = [getattr(adapter, 'last_upload_at', None) for adapter in self.bridge.adapters.values()]
        self.progress['last_publication_at'] = max((stamp for stamp in uploaded if stamp is not None), default=None)
        if result.get('errors'):
            self.progress['error'] = self.progress['error'] or 'DOWNLINK_PROGRESS_PENDING'
            self.progress['failure_stage'] = self.progress['failure_stage'] or 'downlink'
        if result.get('receive_only'):
            receive_only = True
        self.progress['stage'] = 'receive_only' if receive_only else 'degraded' if self.progress['error'] else 'idle'
        return result

    async def _run(self):
        while self._active:
            try:
                await self.run_once()
            except Exception:
                log.warning('V2.2 collector work remains durable; retry on next tick')
            if not self._active:
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def start(self):
        if self._worker is not None and not self._worker.done():
            return
        if not self.legacy_inbox_disabled():
            raise RuntimeError('legacy_xunjia_inbox_must_be_disabled')
        self._active = True
        self._worker = asyncio.create_task(self._run(), name='xunjia-v22-collector')

    async def stop(self):
        self._active = False
        self._wake.set()
        if self._worker is not None:
            # Do not cancel a to_thread native invocation and pretend it never ran.
            worker = self._worker
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=120)
            finally:
                # A terminal failure is reported once; a retry can then finish
                # closing. A still-running worker remains owned on timeout.
                if worker.done():
                    self._worker = None
        async with self._tick_lock:
            pass
        # A port timeout only ends result waiting; its tracked native call can
        # still be using Bus/Store after the collector worker has returned.
        quiescent = self.bridge.native_quiescent
        if callable(quiescent):
            while not quiescent():
                await asyncio.sleep(.05)
