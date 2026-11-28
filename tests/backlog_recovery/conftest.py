"""Portable real-class backlog contracts; pinned wheel by default, no network."""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import tomllib

import pytest

PROJECT = Path(__file__).resolve().parents[2]
FIX_ROOT = Path(os.environ['BACKLOG_FIX_ROOT']) if 'BACKLOG_FIX_ROOT' in os.environ else None
VARIANT = os.environ.get('BACKLOG_VARIANT', 'current')
BASELINE = os.environ.get('BACKLOG_BASELINE', '0') == '1'
RUNTIME_ZIP = os.environ.get('BACKLOG_RUNTIME_ZIP') or os.environ.get('BACKLOG_WHEEL')
assert VARIANT in ('current', 'live')
assert not (BASELINE and RUNTIME_ZIP), 'baseline and packaged runtime are separate evidence gates'
if BASELINE or VARIANT == 'live':
    assert FIX_ROOT is not None, 'live/baseline require explicit BACKLOG_FIX_ROOT'
    source = FIX_ROOT / ('qtrade-current/src' if VARIANT == 'current' else
                         'live-source-before' if BASELINE else 'live-source')
    runtime = FIX_ROOT / ('shared-current' if VARIANT == 'current' else
                          'live-peer-before' if BASELINE else 'live-peer')
else:
    source = PROJECT / 'src'
    explicit = RUNTIME_ZIP or os.environ.get('BACKLOG_RUNTIME_SOURCE')
    if explicit:
        runtime = Path(explicit).resolve()
    else:
        dependencies = tomllib.loads((PROJECT/'pyproject.toml').read_text())['project']['dependencies']
        pins = [re.fullmatch(r'xunjia-collector-runtime==([0-9.]+)', dep.replace(' ','')) for dep in dependencies]
        versions = [match.group(1) for match in pins if match]
        assert len(versions) == 1, 'one exact shared runtime pin required'
        runtime = PROJECT/'vendor'/('xunjia_collector_runtime-'+versions[0]+'-py3-none-any.whl')
assert runtime.exists(), 'selected runtime must exist'
sys.path[:0] = [str(source), str(runtime), str(Path(__file__).resolve().parent)]
if BASELINE and VARIANT == 'current':
    import relay
    import server
    import qtrade_agent.ossbox
    relay.__path__.insert(0, str(FIX_ROOT/'current-before/shared/relay'))
    server.__path__.insert(0, str(FIX_ROOT/'current-before/shared/server'))
    qtrade_agent.ossbox.__path__.insert(0, str(FIX_ROOT/'current-before/qtrade/src/qtrade_agent/ossbox'))

MODULES = ('qtrade_agent.ossbox.xunjia_v22', 'relay.protocol', 'relay.qtrade_native_port',
           'relay.collector_bridge', 'server.receiver_ledger', 'server.transports',
           'server.file_gateway_transport', 'server.institution_transport')


def imported_sources():
    records = {}
    for name in MODULES:
        module = sys.modules[name]
        origin = module.__file__
        raw = module.__spec__.loader.get_data(origin)
        expected = str(source if name.startswith('qtrade_agent.') else runtime)
        if BASELINE and VARIANT == 'current' and name in (
            'qtrade_agent.ossbox.xunjia_v22','relay.collector_bridge',
            'server.receiver_ledger','server.transports','server.file_gateway_transport'):
            expected = str(FIX_ROOT/'current-before')
        assert origin.startswith(expected+'/'), 'production import escaped selected tree: '+name+' '+origin
        records[name] = {'path':origin,'sha256':hashlib.sha256(raw).hexdigest()}
    return records


def pytest_collection_finish(session):
    session.config._backlog_sources = imported_sources()


def pytest_sessionfinish(session, exitstatus):
    before = getattr(session.config, '_backlog_sources', None)
    if before is None:
        return
    after = imported_sources()
    report = {'variant':VARIANT,'baseline':BASELINE,'runtime':str(runtime),
              'runtime_sha256':hashlib.sha256(runtime.read_bytes()).hexdigest() if runtime.is_file() else None,
              'imports':before,'unchanged_during_run':before==after,'exitstatus':int(exitstatus)}
    target = os.environ.get('BACKLOG_IMPORT_REPORT')
    if target:
        Path(target).write_text(json.dumps(report,indent=2)+'\n')
    assert before == after, 'production sources changed during this test run; rerun the frozen candidate'


@pytest.fixture(autouse=True)
def prohibit_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('REAL_NETWORK_FORBIDDEN')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket.socket, 'connect_ex', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)
