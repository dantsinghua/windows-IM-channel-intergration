"""Synthetic inputs exercise real host, port, bridge, ledger and transport classes.

Only external gateway, account journal and native Bus boundaries are fakes.
All state belongs to pytest tmp_path. No existing test or product is modified.
"""
import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from qtrade_agent.ossbox.xunjia_v22 import XunjiaV22Host
from qtrade_agent.store import Store
from relay.collector_bridge import CollectorBridge
from relay.protocol import Binding, Codec, ProtocolError, digest, envelope, result
from relay.qtrade_native_port import QTradeNativePort
from server.file_gateway_transport import FileGatewayTransport
from server.institution_transport import InstitutionTransport
from server.receiver_ledger import ReceiverLedger


class Clock:
    now = 1800000000.0

    def __call__(self):
        return self.now


class Gateway:
    def __init__(self, name):
        self.queue_identity = ('synthetic.invalid', name)
        self.downloads = []
        self.uploads = []
        self.failure = False

    def pending(self):
        return len(self.downloads)

    def download(self):
        return self.downloads.pop(0) if self.downloads else None

    def upload(self, name, blob):
        self.uploads.append((name, blob))
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure:
            raise TimeoutError('SYNTHETIC_UPLOAD_UNKNOWN')
        return {'file_key': name}


def binding():
    return Binding('synthetic-owner', 'synthetic-account', 'synthetic-workbench',
                   b's' * 32, b'k' * 32, channel='wechat')


def command(b, clock):
    return dict(owner_user_id=b.owner_user_id, account_uid=b.account_uid,
                workbench_id=b.workbench_id, channel=b.channel,
                command_id='cmd-001', peer_id='wxpeer-cGVlcg', text='synthetic reply',
                content_hash=hashlib.sha256(b'synthetic reply').hexdigest(),
                control_version=1, context_id='context-001', transport='oss',
                business_version='2.2', account_epoch=0, kind='send_text', op='send_text',
                source_watermark=0, expires_at=clock()+10000)


def transport(tmp_path, *, role='service', institution=False):
    b, clock = binding(), Clock()
    incoming, outgoing = Gateway('in'), Gateway('out')
    cls = InstitutionTransport if institution else FileGatewayTransport
    kwargs = {'institution_owner': b.owner_user_id} if institution else {}
    def reopen():
        return cls(b, incoming, outgoing, tmp_path/'transport.sqlite', role=role,
                   clock=clock, **kwargs)
    return SimpleNamespace(b=b, clock=clock, incoming=incoming, outgoing=outgoing,
                           adapter=reopen(), reopen=reopen)


class Journal:
    def list_accounts(self, channel=None):
        return [dict(id='wx-test', self_uid='synthetic-account', state='running')]

    def native_identity(self, account_id):
        return {'epoch': 1, 'outbox_seq': 0}


class Bus:
    supports_xunjia_v22_guard = True

    def __init__(self):
        self.calls = []

    async def submit(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError('NATIVE_SEND_FORBIDDEN')


@pytest.fixture
def host_env(tmp_path):
    env = transport(tmp_path, role='collector', institution=True)
    env.loop = asyncio.new_event_loop()
    env.bus, env.journal = Bus(), Journal()
    source = Store(":memory:").open()
    env.journal.con = source.con
    def provider(event):
        return {'media': [{**m, 'state': 'pending'} for m in event['media']],
                'attachments': [], 'media_state': 'pending'}
    env.provider = provider
    def reopen():
        env.ledger = ReceiverLedger(tmp_path/'receiver.sqlite', env.b, clock=env.clock)
        env.port = QTradeNativePort(binding=env.b, store=env.journal, bus=env.bus,
            loop=env.loop, legacy_inbox_disabled=lambda: True, identity_epoch=1)
        env.bridge = CollectorBridge(ledger=env.ledger, adapters={'oss': env.adapter},
            native_send=env.port.native_send, native_reconcile=env.port.native_reconcile)
        env.host = XunjiaV22Host(store=env.journal, bus=env.bus, loop=env.loop,
            binding=env.b, bridge=env.bridge, port=env.port,
            state_path=tmp_path/'host.sqlite', legacy_inbox_disabled=lambda: True,
            media_provider=lambda event: env.provider(event))
        return env.host
    env.reopen_host = reopen
    reopen()
    yield env
    env.loop.close()
    source.close()


def observe(env, *, native='native-image', image=True, direction='out'):
    payload = dict(id='message-'+native, account_id='wx-test', session_id='wx-test:peer',
        channel='wechat', ext_msg_id=native, dir=direction, text='synthetic native text',
        ts_ms=env.clock()*1000, type='image' if image else 'text', identity_epoch=1,
        media=[{'type':'image', 'url':'/synthetic/original-image'}] if image else [])
    env.host.observe(event='message', payload=payload, account_id='wx-test',
        event_id='outbox-'+native, channel='wechat', source_seq=1 if image else 2)
    with env.host._db() as db:
        row = db.execute('SELECT body FROM host_event ORDER BY rowid DESC LIMIT 1').fetchone()
    assert row is not None, 'fixture must enter real observe/stage_out'
    return json.loads(row[0])


def test_out_image_keeps_frozen_native_facts_and_publishes_media_separately(host_env):
    env = host_env
    original = observe(env)
    with env.ledger._db() as db:
        frozen = json.loads(db.execute('SELECT data FROM rx_deferred').fetchone()[0])
    assert frozen == original
    env.loop.run_until_complete(env.host.run_once())
    with env.adapter.store.db() as db:
        rows = db.execute('SELECT data FROM tx_event WHERE id=?', (original['event_id'],)).fetchall()
    assert len(rows) == 1, 'image must publish without conflicting with observe-frozen facts'
    published = json.loads(rows[0][0])
    assert {k:v for k,v in published.items() if k != 'source_seq'} == original
    with env.host._db() as db:
        saved = json.loads(db.execute('SELECT body FROM host_event').fetchone()[0])
    assert saved == original, 'media derivation must not rewrite immutable host_event'
    wire = [env.adapter.codec.unpack(blob) for _,blob in env.outgoing.uploads]
    assert any(e['kind']=='manifest' and e['payload'].get('op')=='native_media' for e in wire)


@pytest.mark.parametrize('ambiguous', [False, True], ids=['uploaded', 'unknown'])
def test_query_is_bounded_across_time_and_restart(tmp_path, ambiguous):
    env = transport(tmp_path)
    cmd = command(env.b, env.clock)
    env.outgoing.failure = ambiguous
    env.adapter.reconcile(cmd)
    assert len(env.outgoing.uploads) == 1
    for offset in (31, 61, 601, 3601):
        env.clock.now = 1800000000.0 + offset
        env.adapter = env.reopen()
        env.adapter.reconcile(cmd)
    assert len(env.outgoing.uploads) == 1, 'unresolved query must not mint new upload identities'
    with env.adapter.store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM tx_outbox WHERE op LIKE 'query%'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM tx_outbox WHERE op='command'").fetchone()[0] == 0
