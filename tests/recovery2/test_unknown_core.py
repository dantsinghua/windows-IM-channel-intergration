from harness import host_env, observe
from relay.file_gateway import FileGatewayError

def tick(env):
    return env.loop.run_until_complete(env.host.run_once())

def test_local_unknown_refusal_does_not_postpone_actual_data_retry(host_env):
    env = host_env
    observe(env, image=False, direction='in')
    env.host._active = True
    env.outgoing.failure = True
    tick(env)
    assert len(env.outgoing.uploads) == 1
    original = env.outgoing.uploads[0][1]
    env.outgoing.failure = False
    for _ in range(4):
        env.clock.now += 10
        try:
            env.adapter.flush_events()
        except FileGatewayError:
            pass
        env.adapter.retry_data()
    assert len(env.outgoing.uploads) == 2, \
        'Local UNKNOWN refusals must not refresh last_at and starve the 30s retry'
    assert env.outgoing.uploads[1][1] == original
    with env.adapter.store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM fg_upload WHERE state='UNKNOWN'").fetchone()[0] == 1
