"""Independent counterexamples beyond the frozen minimal RED cases."""
import asyncio
import base64
import copy
import hashlib
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from relay.gateway_paths import CONTRACT
from relay.file_gateway import FileGatewayError
from relay.protocol import ProtocolError, digest, envelope, result, session_reset_hash
from server.file_gateway_transport import CollectorNotReady
from test_backlog_contract import command, host_env as host_env, observe, transport


def tick(env):
    """A safe failure may be surfaced, but the persisted state must meet the contract."""
    try:
        return env.loop.run_until_complete(env.host.run_once())
    except Exception as exc:
        return {'raised_type': type(exc).__name__}


def save_legacy_head(env, original):
    legacy = copy.deepcopy(original)
    legacy.update(env.provider(copy.deepcopy(original)))
    legacy['media_manifest_id'] = 'native-media-' + digest([
        env.b.account_uid, env.port.channel, original['event_id']])
    with env.host._db() as db:
        db.execute('UPDATE host_event SET body=? WHERE event_id=?',
                   (json.dumps(legacy), original['event_id']))
    return legacy


def event_rows(env):
    with env.adapter.store.db() as db:
        return [json.loads(r[0]) for r in db.execute('SELECT data FROM tx_event')]


def test_old_enhanced_head_recovers_against_frozen_receiver_facts(host_env):
    env = host_env
    original = observe(env)
    save_legacy_head(env, original)
    env.reopen_host()
    tick(env)
    rows = event_rows(env)
    assert len(rows) == 1, 'verifiable legacy media derivation must not block forever'
    assert {k:v for k,v in rows[0].items() if k != 'source_seq'} == original
    with env.host._db() as db:
        row = db.execute('SELECT body,published FROM host_event').fetchone()
    assert json.loads(row[0]) == original
    assert row[1] == 1


@pytest.mark.parametrize('tamper', [
    'text', 'ext_msg_id', 'native_message_id', 'native_account_uid',
    'identity_epoch', 'peer_id', 'original_media_url', 'added_media', 'removed_media',
])
def test_legacy_recovery_refuses_changed_immutable_facts(host_env, tamper):
    env = host_env
    original = observe(env)
    legacy = save_legacy_head(env, original)
    if tamper == 'original_media_url':
        legacy['media'][0]['url'] = '/synthetic/forged-reference'
    elif tamper == 'added_media':
        legacy['media'].append({'type':'image', 'url':'/synthetic/injected'})
    elif tamper == 'removed_media':
        legacy['media'] = []
    elif tamper == 'identity_epoch':
        legacy[tamper] = 2
    else:
        legacy[tamper] = 'forged-value'
    with env.host._db() as db:
        db.execute('UPDATE host_event SET body=?', (json.dumps(legacy),))
    env.reopen_host()
    tick(env)
    assert event_rows(env) == [], 'a conflicting legacy head must not be published'
    with env.host._db() as db:
        saved = db.execute('SELECT body,published FROM host_event').fetchone()
    assert saved[1] == 0, 'conflict must not be hidden by marking published'
    assert json.loads(saved[0]) == legacy, 'reject without silently rewriting evidence'
    with env.ledger._db() as db:
        frozen = json.loads(db.execute('SELECT data FROM rx_deferred').fetchone()[0])
    assert frozen == original
    assert env.bus.calls == []


@pytest.mark.parametrize('field,value', [
    ('text','forged'), ('native_account_uid','other-account'),
    ('ext_msg_id','other-native-id'),
    ('media',[{'type':'image', 'url':'/synthetic/forged'}]),
    ('attachments',[{'sha256':'a'*64, 'size':1}]),
])
def test_receiver_stage_out_remains_strict(host_env, field, value):
    env = host_env
    original = observe(env)
    changed = copy.deepcopy(original)
    changed[field] = value
    with pytest.raises(ProtocolError):
        env.ledger.stage_out(changed, 5)
    with env.ledger._db() as db:
        assert json.loads(db.execute('SELECT data FROM rx_deferred').fetchone()[0]) == original


def put_input(env, kind, body, identity):
    kwargs = {}
    if kind in ('command','query','cancel','receipt'):
        kwargs = {k:body[k] for k in ('command_id','peer_id','content_hash')}
        kwargs['control_version'] = body.get('control_version', 1)
    end = body['expires_at'] if kind == 'command' else env.clock()+10000
    data = envelope(env.b, kind, body, message_id=identity,
        created_at=env.clock(), expires_at=end, **kwargs)
    blob = env.adapter.codec.pack(data)
    env.incoming.downloads.append(SimpleNamespace(name=identity+'.bin', content=blob))
    return data


def safety_inputs(env):
    env.expected_inputs = {}
    cmd = command(env.b, env.clock)
    env.expected_inputs['command'] = put_input(env, 'command', cmd, 'down-command')
    env.expected_inputs['query'] = put_input(env, 'query', cmd, 'down-query')
    reset = dict(reset_id='reset-001', owner_user_id=env.b.owner_user_id,
        account_uid=env.b.account_uid, workbench_id=env.b.workbench_id,
        binding_version=1, expected_account_epoch=0, account_epoch=1,
        transport='oss', phase='request')
    reset['request_hash'] = session_reset_hash(reset)
    env.expected_inputs['session_reset'] = put_input(env, 'session_reset', reset, 'down-reset')
    env.expected_inputs['manifest'] = put_input(env, 'manifest', {'contract':CONTRACT, 'op':'activate_context',
        'context_id':'new-context', 'context_version':2}, 'down-manifest')
    # Real business handler would mutate the receiver; do not mock the mutation.
    def manifest_handler(data):
        env.ledger.activate_context(data['payload']['context_id'], data['payload']['context_version'],
            published_source_highwater=env.adapter.store.source_highwater)
    env.adapter.manifest_handler = manifest_handler


def assert_received_but_not_executed(env):
    with env.adapter.store.db() as db:
        journal = db.execute("SELECT state,blob FROM fg_download WHERE blob IS NOT NULL").fetchall()
        messages = db.execute('SELECT kind,acked FROM tx_message').fetchall()
        sources = db.execute('SELECT acked FROM tx_source').fetchall()
        receipts = db.execute("SELECT COUNT(*) FROM tx_publication WHERE json_extract(data,'$.kind') IN ('receipt','session_reset_ack')").fetchone()[0]
        assert db.execute('SELECT COUNT(*) FROM ip_ack').fetchone()[0] == 0
    decoded = [env.adapter.codec.unpack(bytes(r[1])) for r in journal]
    assert len(decoded) == 4
    assert all(r[0] in ('STORED','STAGED') for r in journal)
    assert {r['kind']:r for r in decoded} == env.expected_inputs, \
        'all four authenticated inputs must be durably received despite upstream failure'
    assert all(r[1] == 0 for r in messages), 'receive-only must not acknowledge business inputs'
    assert all(r[0] == 0 for r in sources)
    assert receipts == 0, 'receive-only must not invent a failed/terminal receipt or reset ACK'
    with env.ledger._db() as db:
        for table in ('rx_command','rx_source','rx_reset','rx_context'):
            assert db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0] == 0, table
    assert env.bus.calls == []
    assert env.native_calls == [], 'receive-only must not invoke native send or reconcile'


def assert_control_progress(env):
    """本地事实已入账时，检查控制包确认、旧命令取消及原生调用隔离。"""
    with env.adapter.store.db() as db:
        journal = db.execute('SELECT blob FROM fg_download WHERE blob IS NOT NULL').fetchall()
        decoded = [env.adapter.codec.unpack(bytes(row[0])) for row in journal]
        assert len(decoded) == 4
        assert {row['kind']: row for row in decoded} == env.expected_inputs
        sources = db.execute('SELECT kind,acked FROM tx_source').fetchall()
        assert len(sources) == 4
        assert {row[0]: row[1] for row in sources} == dict.fromkeys(env.expected_inputs, 1)
    with env.ledger._db() as db:
        assert db.execute('SELECT context_id FROM rx_context').fetchone()[0] == 'new-context'
        # These original inputs carry the old context/epoch, so normal polling
        # must still reject native execution rather than use recovery as a bypass.
        assert db.execute('SELECT status FROM rx_command').fetchone()[0] == 'cancelled'
        assert db.execute('SELECT COUNT(*) FROM rx_reset').fetchone()[0] == 0
    assert env.bus.calls == env.native_calls == []


def prepare_guarded_controls(env):
    env.native_calls = []
    def forbidden_native(cmd):
        env.native_calls.append(cmd)
        raise AssertionError('NATIVE_BOUNDARY_FORBIDDEN')
    env.bridge.native_send = env.bridge.native_reconcile = forbidden_native
    env.host._active = True
    safety_inputs(env)


@pytest.mark.parametrize('failure', ['media','publication','identity','intake'])
def test_upstream_tick_distinguishes_network_uncertainty_from_local_not_ready(host_env, failure):
    env = host_env
    if failure == 'media':
        observe(env)
        original_provider = env.provider

        def corrupted_media(event):
            # 校验真实的内容摘要冲突。普通读取失败由独立的回补用例覆盖。
            facts = original_provider(event)
            facts["_media_blobs"] = {hashlib.sha256(b"expected").hexdigest(): b"corrupt"}
            return facts
        env.provider = corrupted_media
    elif failure == 'publication':
        observe(env, image=False, direction='in')
        env.outgoing.failure = True
    elif failure == 'identity':
        event = observe(env, image=False)
        valid_event = copy.deepcopy(event)
        event['identity_epoch'] = 9
        with env.host._db() as db:
            db.execute('UPDATE host_event SET body=?', (json.dumps(event),))
    else:
        env.host._intake_ok = False
    prepare_guarded_controls(env)
    tick(env)
    if failure == 'publication':
        assert_control_progress(env)
        env.adapter = env.reopen()
        env.reopen_host()
        assert_control_progress(env)
        return
    assert_received_but_not_executed(env)
    env.adapter = env.reopen()
    env.reopen_host()
    # No background worker is started: inspect actual durable state after reconstruction.
    assert_received_but_not_executed(env)
    # Reconstructing a host does not activate it or prove its local facts ready.
    with pytest.raises(CollectorNotReady, match='COLLECTOR_NOT_READY'):
        env.adapter.poll(limit=4, control_intake=True)
    assert_received_but_not_executed(env)
    # 身份冲突没有可信恢复凭据。单独改回事件内容不能解除持久阻断。
    if failure == 'media':
        env.provider = lambda event: {'media': [{**m, 'state': 'pending'} for m in event['media']],
                                      'attachments': [], 'media_state': 'pending'}
    elif failure == 'identity':
        with env.host._db() as db:
            db.execute('UPDATE host_event SET body=?', (json.dumps(valid_event),))
    env.host._active = True
    env.host._flush_native()
    if failure == "identity":
        with env.host._db() as db:
            blocked = db.execute("SELECT value FROM host_meta WHERE key='intake.fault:blocked'").fetchone()
        assert json.loads(blocked[0]) == "NATIVE_PENDING_IDENTITY_UNVERIFIED"
        assert not env.host._publication_ready()
        with pytest.raises(CollectorNotReady, match='COLLECTOR_NOT_READY'):
            env.adapter.poll(limit=4, control_intake=True)
        assert_received_but_not_executed(env)
        return
    env.adapter.manifest_handler = lambda data: env.ledger.activate_context(
        data['payload']['context_id'], data['payload']['context_version'],
        published_source_highwater=env.adapter.store.source_highwater)
    ready = env.adapter.poll(limit=4, control_intake=True)
    assert {r['kind']:r['envelope'] for r in ready} == {
        k:v for k,v in env.expected_inputs.items() if k != 'manifest'}
    with env.ledger._db() as db:
        assert db.execute('SELECT context_id FROM rx_context').fetchone()[0] == 'new-context'


@pytest.mark.parametrize("direction", ["in", "out"])
def test_missing_media_keeps_fact_and_control_progress(host_env, direction):
    """附件暂不可读时保留已核实的原生事件，回补成功后沿用原事件。"""
    env = host_env
    observe(env, direction=direction)
    original_provider = env.provider

    def unavailable(event):
        raise OSError("media temporarily unavailable")

    env.provider = unavailable
    prepare_guarded_controls(env)
    tick(env)
    assert_control_progress(env)
    assert env.host.progress["error"] == "NATIVE_PUBLICATION_PENDING"
    with env.host._db() as db:
        published = db.execute("SELECT event_id, published, body FROM host_event").fetchall()
        pending = db.execute("SELECT event_id, fingerprint, checked_at FROM host_media").fetchall()
    assert len(published) == len(pending) == 1
    assert published[0]["event_id"] == pending[0]["event_id"]
    assert published[0]["published"] == 1
    assert pending[0]["checked_at"] > 0 and not pending[0]["fingerprint"]
    if direction == "in":
        assert json.loads(published[0]["body"])["media_state"] == "pending"

    env.provider = original_provider
    tick(env)
    assert_control_progress(env)
    with env.host._db() as db:
        restored = db.execute("SELECT event_id, fingerprint, body FROM host_media").fetchone()
        assert db.execute("SELECT COUNT(*) FROM host_event").fetchone()[0] == 1
    assert restored["event_id"] == pending[0]["event_id"]
    assert restored["fingerprint"]
    assert json.loads(restored["body"])["media_state"] == "pending"

    raw = b"synthetic attachment"
    sha = hashlib.sha256(raw).hexdigest()

    def ready(event):
        item = dict(event["media"][0], state="ready", sha256=sha, size=len(raw))
        attachment = {"name": "sample.bin", "size": len(raw), "sha256": sha,
                      "content_base64": base64.b64encode(raw).decode("ascii")}
        return {"media": [item], "attachments": [attachment], "media_state": "ready"}

    env.provider = ready
    tick(env)
    tick(env)
    assert_control_progress(env)
    with env.host._db() as db:
        assert db.execute("SELECT COUNT(*) FROM host_media").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM host_event").fetchone()[0] == 1
    packets = [env.adapter.codec.unpack(blob) for _, blob in env.outgoing.uploads]
    updates = [packet["payload"] for packet in packets if packet["kind"] == "manifest"
               and packet["payload"].get("op") == "native_media"]
    assert [(p["event_id"], p["media_state"]) for p in updates] == [
        (pending[0]["event_id"], "pending"), (pending[0]["event_id"], "ready"),
    ]
    attachment, = updates[-1]["attachments"]
    assert attachment["sha256"] == sha
    assert base64.b64decode(attachment["content_base64"], validate=True) == raw



def test_one_failed_image_does_not_silently_lose_later_text(host_env):
    env = host_env
    first = observe(env)
    later = observe(env, native='later-text', image=False, direction='in')
    def unavailable(event):
        raise OSError('SYNTHETIC_MEDIA_UNAVAILABLE')
    env.provider = unavailable
    tick(env)
    published = {r['event_id'] for r in event_rows(env)}
    with env.host._db() as db:
        saved = {r['event_id']:dict(r) for r in db.execute('SELECT * FROM host_event')}
    assert set(saved) == {first['event_id'], later['event_id']}
    if later['event_id'] not in published:
        assert saved[later['event_id']]['published'] == 0
        assert env.host._intake_ok is False, 'unprogressed text requires explicit safety block'
        env.reopen_host()
        tick(env)
        assert env.host._intake_ok is False, 'durable blocked head must reestablish safety after restart'
    env.provider = lambda event: {'media':[{**m,'state':'pending'} for m in event['media']],
                                  'attachments':[], 'media_state':'pending'}
    tick(env)
    assert later['event_id'] in {r['event_id'] for r in event_rows(env)}, \
        'after dependency recovers, the already-observed text must progress without a new event'


@pytest.mark.parametrize('status', ['pending','unknown'])
@pytest.mark.parametrize('have_packet', [False, True], ids=['claimed-before-crash','upload-journal'])
def test_old_query_bucket_claim_is_adopted_without_new_upload(tmp_path, status, have_packet):
    env = transport(tmp_path)
    cmd = command(env.b, env.clock)
    operation = 'query:60000000'
    env.adapter.store.claim(cmd, operation, 'oss', env.clock())
    env.adapter.store.outcome(cmd, operation, status, 'legacy-submission-evidence')
    if have_packet:
        data = envelope(env.b, 'query', cmd, message_id='query-cmd-001-60000000',
            command_id=cmd['command_id'], peer_id=cmd['peer_id'], content_hash=cmd['content_hash'],
            control_version=cmd['control_version'], created_at=env.clock(), expires_at=env.clock()+604800)
        blob = env.adapter.store.packet(data['message_id'], data, env.adapter.codec)
        env.outgoing.failure = status == 'unknown'
        try:
            env.adapter._publish(data, blob)
        except Exception:
            pass
    before = len(env.outgoing.uploads)
    for offset in (31, 601, 3601):
        env.clock.now = 1800000000.0 + offset
        env.adapter = env.reopen()
        env.adapter.reconcile(cmd)
    assert len(env.outgoing.uploads) == before, 'legacy query claim already consumed its logical upload allowance'
    with env.adapter.store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM tx_outbox WHERE op='command'").fetchone()[0] == 0


@pytest.mark.parametrize('status', ['sent','failed','cancelled'])
def test_unknown_query_accepts_late_matching_terminal_receipt(tmp_path, status):
    env = transport(tmp_path)
    cmd = command(env.b, env.clock)
    env.outgoing.failure = True
    env.adapter.reconcile(cmd)
    put_input(env, 'receipt', result(cmd,'unknown','synthetic-unknown'), 'receipt-unknown')
    assert env.adapter.reconcile(cmd)['status'] == 'unknown'
    env.clock.now += 601
    env.adapter = env.reopen()
    terminal = result(cmd, status, 'synthetic-native-evidence')
    if status == 'sent':
        terminal['native_id'] = 'native-confirmed-001'
    put_input(env, 'receipt', terminal, 'receipt-terminal')
    actual = env.adapter.reconcile(cmd)
    assert actual['status'] == status, 'unacked UNKNOWN receipt must not starve later matching terminal evidence'
    assert len(env.outgoing.uploads) == 1
    with env.adapter.store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM tx_outbox WHERE op='command'").fetchone()[0] == 0


@pytest.mark.parametrize('change', ['account_uid','text','content_hash','context_id','peer_id'])
def test_query_cannot_adopt_claim_for_other_identity_or_body(tmp_path, change):
    env = transport(tmp_path)
    cmd = command(env.b, env.clock)
    env.adapter.reconcile(cmd)
    changed = dict(cmd)
    changed[change] = 'a'*64 if change == 'content_hash' else 'different-value'
    env.clock.now += 61
    env.adapter = env.reopen()
    with pytest.raises(ProtocolError):
        env.adapter.reconcile(changed)
    assert len(env.outgoing.uploads) == 1


def test_stop_keeps_worker_owned_until_media_thread_returns(host_env):
    env = host_env
    observe(env)
    entered, release = threading.Event(), threading.Event()
    def blocking(event):
        entered.set()
        if not release.wait(5):
            raise AssertionError('TEST_RELEASE_TIMEOUT')
        raise OSError('SYNTHETIC_MEDIA_UNAVAILABLE')
    env.provider = blocking
    async def scenario():
        await env.host.start()
        worker = env.host._worker
        for _ in range(200):
            if entered.is_set():break
            await asyncio.sleep(.01)
        assert entered.is_set()
        stopping = asyncio.create_task(env.host.stop())
        try:
            await asyncio.sleep(.05)
            assert not stopping.done(), 'stop must wait for admitted media thread'
            assert env.host._worker is worker
            assert not worker.done()
        finally:
            release.set()
        await asyncio.wait_for(stopping, 3)
        assert worker.done()
        assert env.host._worker is None
    env.loop.run_until_complete(scenario())
    assert env.bus.calls == []


def test_cancelled_tick_retains_thread_and_serializes_next_tick(host_env):
    env = host_env
    observe(env)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def blocking(event):
        calls.append(1)
        entered.set()
        if not release.wait(5):
            raise AssertionError('TEST_RELEASE_TIMEOUT')
        raise OSError('SYNTHETIC_MEDIA_UNAVAILABLE')
    env.provider = blocking
    async def scenario():
        first = asyncio.create_task(env.host.run_once())
        for _ in range(200):
            if entered.is_set():break
            await asyncio.sleep(.01)
        assert entered.is_set()
        first.cancel()
        second = asyncio.create_task(env.host.run_once())
        try:
            await asyncio.sleep(.05)
            assert not first.done(), 'cancelled waiter must retain its in-flight thread'
            assert not second.done()
            assert len(calls) == 1, 'next tick must not overlap the still-owned first tick'
        finally:
            release.set()
            outcomes = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 3)
        assert isinstance(outcomes[0], asyncio.CancelledError)
        assert len(calls) == 2
    env.loop.run_until_complete(scenario())


def test_stop_waits_for_manual_tick_without_background_worker(host_env):
    env = host_env
    observe(env)
    entered, release = threading.Event(), threading.Event()
    def blocking(event):
        entered.set()
        if not release.wait(5):
            raise AssertionError('TEST_RELEASE_TIMEOUT')
        raise OSError('SYNTHETIC_MEDIA_UNAVAILABLE')
    env.provider = blocking
    async def scenario():
        active = asyncio.create_task(env.host.run_once())
        for _ in range(200):
            if entered.is_set():break
            await asyncio.sleep(.01)
        assert entered.is_set()
        stopping = asyncio.create_task(env.host.stop())
        try:
            await asyncio.sleep(.05)
            assert not stopping.done(), 'stop must own manually admitted tick threads too'
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(active, stopping, return_exceptions=True), 3)
    env.loop.run_until_complete(scenario())


def test_replay_page_boundary_does_not_open_business_gate(host_env, tmp_path):
    env = host_env
    db = sqlite3.connect(tmp_path/'source-journal.sqlite', check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE events_outbox(seq INTEGER PRIMARY KEY,event_id TEXT,event TEXT,account_id TEXT,channel TEXT,payload_json TEXT,ts_ms REAL,target TEXT)')
    env.journal.con = db
    # First page has no relevant message; the safety-relevant native fact is 201.
    for seq in range(1, 202):
        payload = dict(id='replay-'+str(seq), account_id='wx-test', session_id='wx-test:peer',
            channel='wechat', ext_msg_id='native-replay-'+str(seq), dir='out',
            text='synthetic unreplayed fact', ts_ms=env.clock()*1000, type='text', identity_epoch=1)
        db.execute('INSERT INTO events_outbox VALUES(?,?,?,?,?,?,?,?)',
            (seq, 'replay-'+str(seq), 'status' if seq<=200 else 'message',
             'wx-test','wechat',json.dumps(payload),env.clock()*1000,'ws'))
    db.commit()
    env.native_calls = []
    env.bridge.native_send = lambda cmd: env.native_calls.append(cmd) or result(cmd,'sent','synthetic-proof')
    env.bridge.native_reconcile = lambda cmd: env.native_calls.append(cmd) or result(cmd,'unknown','synthetic-proof')
    env.host._active = True
    safety_inputs(env)
    try:
        tick(env)
        assert_received_but_not_executed(env)
        with env.host._db() as saved:
            assert saved.execute("SELECT value FROM host_meta WHERE key='replayed_seq'").fetchone()[0] == '200'
        assert env.host.permission(command(env.b, env.clock)) is False, \
            'unseen page 201 can contain an overriding human fact'
    finally:
        del env.journal.con
        db.close()


def test_publication_recovery_releases_receive_only_and_executes_once(host_env):
    env = host_env
    env.ledger.activate_context('context-001', 1)
    observe(env, image=False, direction='in')
    cmd = command(env.b, env.clock)
    cmd['source_watermark'] = 1
    incoming = put_input(env, 'command', cmd, 'recovery-command')
    native = []
    def native_send(value):
        native.append(copy.deepcopy(value))
        return {'status':'sent', 'evidence':'synthetic-native-confirmed', 'native_id':'native-proof-001'}
    env.bridge.native_send = native_send
    env.host._active = True
    env.outgoing.failure = FileGatewayError('SYNTHETIC_UPLOAD_REJECTED', ambiguous=False)
    tick(env)
    with env.adapter.store.db() as db:
        journal = db.execute('SELECT blob FROM fg_download WHERE blob IS NOT NULL').fetchall()
        assert len(journal) == 1 and env.adapter.codec.unpack(bytes(journal[0][0])) == incoming
        assert db.execute('SELECT COUNT(*) FROM tx_source WHERE acked=1').fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM tx_publication WHERE json_extract(data,'$.kind')='receipt'").fetchone()[0] == 0
    with env.ledger._db() as db:
        assert db.execute('SELECT COUNT(*) FROM rx_command').fetchone()[0] == 0
    assert native == []
    env.outgoing.failure = False
    # Bounded scheduler ticks only; no new event or manual ledger mutation.
    for _ in range(3):
        tick(env)
    assert native == [cmd], 'recovered publication must allow the persisted legitimate command exactly once'
    with env.adapter.store.db() as db:
        assert db.execute('SELECT COUNT(*) FROM tx_source WHERE acked=1').fetchone()[0] == 1
    with env.ledger._db() as db:
        assert db.execute('SELECT status FROM rx_command').fetchone()[0] == 'sent'
    receipts = [env.adapter.codec.unpack(blob) for _,blob in env.outgoing.uploads
                if env.adapter.codec.unpack(blob)['kind']=='receipt']
    assert receipts and all(r['payload']['status']=='sent' for r in receipts)


def test_unknown_publication_allows_ready_poll_without_original_event_replay(host_env):
    env = host_env
    observe(env, image=False, direction='in')
    env.host._active = True
    env.native_calls = []
    env.bridge.native_send = lambda cmd: env.native_calls.append(cmd) or result(cmd,'sent','synthetic-proof')
    env.bridge.native_reconcile = lambda cmd: env.native_calls.append(cmd) or result(cmd,'unknown','synthetic-proof')
    env.outgoing.failure = True
    safety_inputs(env)
    tick(env)
    assert_control_progress(env)
    def event_uploads():
        return [(name, blob) for name, blob in env.outgoing.uploads
                if env.adapter.codec.unpack(blob)['kind'] == 'event']
    original_uploads = event_uploads()
    assert len(original_uploads) == 1
    with env.adapter.store.db() as db:
        original_delivery = tuple(db.execute(
            "SELECT id,fingerprint,blob,first_at,last_at,attempts,acked FROM ip_delivery WHERE kind='event'").fetchone())
        original_unknown = [tuple(row) for row in db.execute("SELECT * FROM fg_upload WHERE state='UNKNOWN'")]
    assert original_unknown
    env.outgoing.failure = False
    for _ in range(3):
        tick(env)
    assert_control_progress(env)
    assert event_uploads() == original_uploads, 'same-clock ticks must not replay the original UNKNOWN event'
    with env.adapter.store.db() as db:
        assert tuple(db.execute(
            "SELECT id,fingerprint,blob,first_at,last_at,attempts,acked FROM ip_delivery WHERE kind='event'").fetchone()) == original_delivery
        assert [tuple(row) for row in db.execute("SELECT * FROM fg_upload WHERE state='UNKNOWN'")] == original_unknown
    assert env.host.permission(command(env.b, env.clock)) is False
