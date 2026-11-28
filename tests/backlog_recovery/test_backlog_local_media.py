"""Legacy local media IDs require a real synthetic Store ownership proof."""
import copy
import json

import pytest

from qtrade_agent.models import Message, Session
from qtrade_agent.store import Store
from test_backlog_contract import host_env
from test_backlog_matrix import event_rows, save_legacy_head, tick


@pytest.mark.parametrize('case', [
    'valid', 'foreign_positive_id', 'changed_key', 'changed_path',
    'same_id_other_account', 'same_id_other_message', 'missing_mapping',
])
def test_local_media_id_recovery_requires_store_bound_native_reference(host_env, tmp_path, case):
    env = host_env
    store = Store(str(tmp_path/'synthetic-agent.sqlite'), clock=lambda: int(env.clock()*1000)).open()
    try:
        for account, uid in [('wx90',env.b.account_uid), ('wx91','other-synthetic-account')]:
            store.ensure_account(account,'wechat',state='running',self_uid=uid)
            store.settings_set('relay.identity.'+account, {'epoch':1, 'outbox_seq':0})
        reference = {'key':'native-image-key', 'kind':'image', 'wa_path':'/wa/v1/wechat/media/synthetic-original'}
        stored_media = [{**reference, 'media_id':42, 'state':'pending'}]
        msg = Message(account_id='wx90', channel='wechat', session=Session('wx90','peer','private'),
            dir='out',type='image',text='synthetic media message',ts_ms=int(env.clock()*1000),
            source='chatlog',ext_msg_id='native-image-local-id',media=stored_media)
        store.ingest_batch([msg])
        other = Message(account_id='wx91', channel='wechat', session=Session('wx91','peer','private'),
            dir='out',type='image',text='other synthetic message',ts_ms=int(env.clock()*1000),
            source='chatlog',ext_msg_id='other-native',media=stored_media)
        store.ingest_batch([other])
        env.journal = store
        env.reopen_host()
        payload = dict(id=msg.id,account_id='wx90',session_id='wx90:peer',channel='wechat',
            ext_msg_id=msg.ext_msg_id,dir='out',type='image',text=msg.text,
            ts_ms=msg.ts_ms,identity_epoch=1,media=[reference])
        env.host.observe(event='message',payload=payload,account_id='wx90',event_id='local-media-observation',
                         channel='wechat',source_seq=1)
        with env.host._db() as db:
            original = json.loads(db.execute('SELECT body FROM host_event').fetchone()[0])
        env.provider = lambda event: {'media':copy.deepcopy(stored_media), 'attachments':[], 'media_state':'pending'}
        legacy = save_legacy_head(env, original)
        if case == 'foreign_positive_id':
            legacy['media'][0]['media_id'] = 99
        elif case == 'changed_key':
            legacy['media'][0]['key'] = 'forged-key'
        elif case == 'changed_path':
            legacy['media'][0]['wa_path'] = '/wa/v1/wechat/media/forged'
        elif case == 'same_id_other_account':
            with store._tx() as db:
                db.execute("UPDATE messages SET account_id='wx91',session_id='wx91:peer' WHERE id=?", (msg.id,))
        elif case == 'same_id_other_message':
            with store._tx() as db:
                db.execute("UPDATE messages SET ext_msg_id='forged-native' WHERE id=?", (msg.id,))
        elif case == 'missing_mapping':
            with store._tx() as db:
                db.execute('UPDATE messages SET media_json=? WHERE id=?', (json.dumps([reference]),msg.id))
        with env.host._db() as db:
            db.execute('UPDATE host_event SET body=?', (json.dumps(legacy),))
        env.reopen_host()
        tick(env)
        rows = event_rows(env)
        if case == 'valid':
            assert len(rows) == 1, 'verified appended local media_id must recover the old enhanced head'
            assert {k:v for k,v in rows[0].items() if k != 'source_seq'} == original
            assert store.con.execute('SELECT COUNT(*) FROM media').fetchone()[0] == 0
            manifests = [env.adapter.codec.unpack(blob)['payload'] for _,blob in env.outgoing.uploads
                         if env.adapter.codec.unpack(blob)['kind'] == 'manifest']
            assert any(p.get('op') == 'native_media' and p.get('media_state') == 'pending'
                       and not p.get('attachments') for p in manifests), \
                'missing media entity permits original fact publication, never fabricated image readiness'
        else:
            assert rows == [], 'a positive media_id is not proof of account/message/reference ownership'
            with env.host._db() as db:
                saved = db.execute('SELECT body,published FROM host_event').fetchone()
            assert json.loads(saved[0]) == legacy and saved[1] == 0
        with env.ledger._db() as db:
            assert json.loads(db.execute('SELECT data FROM rx_deferred').fetchone()[0]) == original
        assert env.bus.calls == []
    finally:
        store.close()
