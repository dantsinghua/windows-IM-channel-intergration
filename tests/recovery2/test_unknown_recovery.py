import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from harness import (Gateway, command, host_env as host_env, observe, put_input, safety_inputs,
                     assert_received_but_not_executed)
from relay.protocol import ProtocolError
from relay.gateway_paths import CONTRACT
from server.institution_transport import InstitutionTransport
from test_unknown_core import tick

def peer_for(env, tmp_path):
    inbound, outbound = Gateway('peer-in'), Gateway('peer-out')
    peer = InstitutionTransport(env.b, inbound, outbound, tmp_path/'peer.sqlite',
        role='service', institution_owner=env.b.owner_user_id, clock=env.clock)
    return peer, inbound, outbound

def peer_ack_event(env, tmp_path, blob):
    peer, inbound, outbound = peer_for(env, tmp_path)
    inbound.downloads.append(SimpleNamespace(name='event.bin', content=blob))
    rows = peer.poll()
    assert len(rows) == 1 and rows[0]['kind'] == 'event'
    peer.ack(rows[0]['source_token'])
    peer.poll()
    packets = [(name, body) for name, body in outbound.uploads
               if peer.codec.unpack(body)['payload'].get('op') == 'data_ack']
    assert len(packets) == 1
    for name, body in packets:
        env.incoming.downloads.append(SimpleNamespace(name=name, content=body))

def unknown_first_event(env):
    observe(env, image=False, direction='in')
    env.host._active = True
    env.outgoing.failure = True
    tick(env)
    assert len(env.outgoing.uploads) == 1
    env.outgoing.failure = False
    return env.outgoing.uploads[0][1]

@pytest.mark.parametrize('outbound_pending', [0, 2571])
def test_verified_ack_unblocks_original_command_without_new_command_or_lost_unknown(host_env, tmp_path, outbound_pending):
    env = host_env
    env.ledger.activate_context('context-001', 1)
    blob = unknown_first_event(env)
    env.outgoing.downloads = [object()] * outbound_pending
    peer_ack_event(env, tmp_path, blob)
    cmd = command(env.b, env.clock)
    cmd['source_watermark'] = 1
    put_input(env, 'command', cmd, 'original-down-command')
    native = []
    def send(value):
        native.append(copy.deepcopy(value))
        return {'status': 'sent', 'evidence': 'synthetic-proof', 'native_id': 'proof-1'}
    env.bridge.native_send = send
    for _ in range(4):
        env.clock.now += 10
        tick(env)
    with env.adapter.store.db() as db:
        assert db.execute('SELECT acked FROM ip_delivery WHERE kind=\'event\'').fetchone()[0] == 1, \
            'Valid peer ACK must progress even with upstream UNKNOWN and nonempty outbound FIFO'
        assert db.execute("SELECT COUNT(*) FROM fg_upload WHERE state='UNKNOWN'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM tx_outbox WHERE op='command'").fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM tx_event_route WHERE uploaded=0').fetchone()[0] == 0
    assert native == [cmd], 'The persisted original command executes once after local facts/barriers are ready'
    wire = [env.adapter.codec.unpack(packet) for _, packet in env.outgoing.uploads]
    assert all(packet['kind'] != 'command' for packet in wire)
    assert sum(packet['kind'] == 'event' for packet in wire) == 1
    with env.ledger._db() as db:
        assert [tuple(r) for r in db.execute('SELECT command_id,status FROM rx_command')] == [('cmd-001', 'sent')]

def test_nonempty_remote_fifo_never_replays_unknown_data(host_env):
    env = host_env
    blob = unknown_first_event(env)
    env.outgoing.downloads = [object()] * 2571
    for _ in range(5):
        env.clock.now += 61
        tick(env)
        env.adapter.retry_data()
    assert len(env.outgoing.uploads) == 1
    assert env.outgoing.uploads[0][1] == blob
    with env.adapter.store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM fg_upload WHERE state='UNKNOWN'").fetchone()[0] == 1
        assert db.execute('SELECT acked FROM ip_delivery').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM tx_event_route WHERE uploaded=0').fetchone()[0] == 1

def prepare_guarded_controls(env):
    env.host._active = True
    env.native_calls = []
    def forbidden(cmd):
        env.native_calls.append(cmd)
        raise AssertionError('UNREADY_NATIVE_FORBIDDEN')
    env.bridge.native_send = env.bridge.native_reconcile = forbidden
    safety_inputs(env)


@pytest.mark.parametrize('gate', ['intake', 'identity', 'replay', 'legacy', 'native_fact'])
def test_unready_local_facts_keep_all_business_side_effects_zero(host_env, gate):
    env = host_env
    if gate == 'intake':
        env.host._intake_ok = False
    elif gate == 'identity':
        observe(env, image=False, direction='in')
        env.journal.native_identity = lambda account_id: {'epoch': 9, 'outbox_seq': 0}
    elif gate == 'replay':
        # 每轮最多重放 200 条。前两轮结束时都必须还有实际积压。
        with env.journal.con as db:
            db.executemany(
                "INSERT INTO events_outbox(event_id,target,event,ts_ms,payload_json) "
                "VALUES(?, 'ws', 'account_state', ?, '{}')",
                [(f"replay-{i}", i) for i in range(1, 402)],
            )
    elif gate == 'legacy':
        env.host.legacy_inbox_disabled = lambda: False
    else:
        observe(env)
        original_provider = env.provider

        def corrupted_media(event):
            facts = original_provider(event)
            facts["_media_blobs"] = {hashlib.sha256(b"expected").hexdigest(): b"corrupt"}
            return facts

        env.provider = corrupted_media
    prepare_guarded_controls(env)
    for _ in range(2):
        tick(env)
        assert_received_but_not_executed(env)
    if gate == 'native_fact':
        # Frozen native events are still allowed; incomplete media must prevent
        # execution, reset, receipts and business ACKs, not erase canonical_out.
        assert all(env.adapter.codec.unpack(blob)['kind'] == 'event'
                   for _, blob in env.outgoing.uploads)
    else:
        assert env.outgoing.uploads == []
    if gate == "replay":
        with env.host._db() as db:
            cursor = db.execute("SELECT value FROM host_meta WHERE key='replayed_seq'").fetchone()
        assert int(cursor[0]) == 400
        assert not env.host._replay_ready
        tick(env)
        with env.host._db() as db:
            cursor = db.execute("SELECT value FROM host_meta WHERE key='replayed_seq'").fetchone()
        assert int(cursor[0]) == 401
        assert_recovered_controls(env)


def assert_recovered_controls(env):
    assert env.host._replay_ready
    with env.adapter.store.db() as db:
        sources = db.execute("SELECT kind, acked FROM tx_source ORDER BY kind").fetchall()
        assert [tuple(row) for row in sources] == [
            ("command", 1), ("manifest", 1), ("query", 1), ("session_reset", 1),
        ]
    with env.ledger._db() as db:
        commands = db.execute("SELECT status FROM rx_command").fetchall()
        assert [row[0] for row in commands] == ["cancelled"]
        assert db.execute("SELECT COUNT(*) FROM rx_reset").fetchone()[0] == 0
    assert env.bus.calls == env.native_calls == []


@pytest.mark.parametrize("condition", ["empty_replay", "deferred_media"])
def test_recovered_facts_keep_control_processing_idempotent(host_env, condition):
    env = host_env
    if condition == "empty_replay":
        env.host._replay_ready = False
    else:
        observe(env)

        def unavailable(event):
            raise OSError("media temporarily unavailable")

        env.provider = unavailable
    prepare_guarded_controls(env)
    for _ in range(2):
        tick(env)
        assert_recovered_controls(env)
    if condition == "deferred_media":
        with env.host._db() as db:
            published, = db.execute("SELECT event_id FROM host_event WHERE published=1").fetchall()
            queued, = db.execute("SELECT body FROM host_media WHERE checked_at>0 AND fingerprint=''").fetchall()
        assert json.loads(queued[0])["event_id"] == published[0]


def test_same_delivery_id_with_changed_data_cannot_retry(host_env):
    env = host_env
    blob = unknown_first_event(env)
    data = env.adapter.codec.unpack(blob)
    changed = copy.deepcopy(data)
    changed['payload']['text'] = 'forged-change'
    with pytest.raises(ProtocolError):
        env.adapter._publish(changed, env.adapter.codec.pack(changed))
    assert len(env.outgoing.uploads) == 1
    with env.adapter.store.db() as db:
        assert bytes(db.execute('SELECT blob FROM ip_delivery').fetchone()[0]) == blob

def test_wrong_fingerprint_ack_cannot_confirm_unknown_upload(host_env):
    env = host_env
    blob = unknown_first_event(env)
    data = env.adapter.codec.unpack(blob)
    put_input(env, 'manifest', {'contract': CONTRACT, 'op': 'data_ack',
        'items': [{'id': data['message_id'], 'fingerprint': '0' * 64}]}, 'wrong-ack')
    env.outgoing.downloads = [object()] * 2571
    tick(env)
    with env.adapter.store.db() as db:
        assert db.execute('SELECT acked FROM ip_delivery').fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM fg_upload WHERE state='UNKNOWN'").fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM tx_event_route WHERE uploaded=0').fetchone()[0] == 1

def test_data_retry_waits_for_interval_and_remains_bounded(host_env):
    env = host_env
    blob = unknown_first_event(env)
    env.clock.now += 29
    env.adapter.retry_data()
    assert len(env.outgoing.uploads) == 1
    env.clock.now += 2
    env.adapter.retry_data()
    assert len(env.outgoing.uploads) == 2
    assert env.outgoing.uploads[1][1] == blob
    for _ in range(20):
        env.adapter.retry_data()
    assert len(env.outgoing.uploads) == 2, 'Idle ticks must not create an unbounded duplicate stream'

def test_transport_recovery_cannot_reset_existing_native_unknown(host_env, tmp_path):
    env = host_env
    env.ledger.activate_context('context-001', 1)
    cmd = command(env.b, env.clock)
    assert env.ledger.execute(cmd, lambda _: {'status': 'unknown', 'evidence': 'synthetic-native-timeout'})['status'] == 'unknown'
    blob = unknown_first_event(env)
    peer_ack_event(env, tmp_path, blob)
    put_input(env, 'command', cmd, 'original-unknown-command')
    def forbidden_send(_):
        pytest.fail('Previously UNKNOWN native command must never execute again')
    env.bridge.native_send = forbidden_send
    env.bridge.native_reconcile = lambda _: {'status': 'unknown', 'evidence': 'synthetic-no-new-proof'}
    for _ in range(3):
        tick(env)
    with env.ledger._db() as db:
        assert [tuple(r) for r in db.execute('SELECT command_id,status FROM rx_command')] == [('cmd-001', 'unknown')]
    with env.adapter.store.db() as db:
        assert db.execute('SELECT acked FROM ip_delivery WHERE kind=\'event\'').fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM tx_outbox WHERE op='command'").fetchone()[0] == 0

def test_successful_same_blob_retry_releases_later_event_without_erasing_unknown(host_env):
    env = host_env
    original = unknown_first_event(env)
    observe(env, native='later-event', image=False, direction='in')
    env.clock.now += 31
    for _ in range(3):
        tick(env)
    packets = [env.adapter.codec.unpack(blob) for _, blob in env.outgoing.uploads]
    events = [packet for packet in packets if packet['kind'] == 'event']
    assert len(events) == 3, 'One original UNKNOWN, one identical retry and one following event'
    assert env.outgoing.uploads[1][1] == original
    assert events[0]['message_id'] == events[1]['message_id']
    assert events[2]['message_id'] != events[0]['message_id']
    with env.adapter.store.db() as db:
        assert db.execute('SELECT COUNT(*) FROM tx_event_route WHERE uploaded=0').fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM fg_upload WHERE state='UNKNOWN'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM tx_outbox WHERE op='command'").fetchone()[0] == 0
