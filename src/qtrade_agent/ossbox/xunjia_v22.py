"""Current V2.2 collector core. It never starts an IM account or a native sender.

The existing Agent owns this worker and its event hook. The institution collector
supplies the transport; this core owns guarded receiver execution and durable state.
"""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager, nullcontext, suppress
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time

from server.file_gateway_transport import publication_network_error, require_collector_ready

from .xunjia_events import CommittedEventJournal, log
from .xunjia_media import MediaPublication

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


class XunjiaV22Host(CommittedEventJournal, MediaPublication):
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
        self._intake_ok = self._replay_ready = True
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
        with closing(db), db:
            yield db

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

    def _network_publication(self, operation, *args):
        try:
            return operation(*args)
        except Exception as exc:
            if not publication_network_error(exc):
                raise
            self._media_publication_pending = True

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
        self.progress.update(stage='native_publication', error=None, failure_stage=None)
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
            operation = self.bridge.receive_only if receive_only else self._downlink_once
            result = await asyncio.to_thread(operation)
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
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=1)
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
