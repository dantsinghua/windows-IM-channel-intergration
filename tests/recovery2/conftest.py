import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import tomllib

import pytest

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
explicit_root = os.environ.get('RECOVERY_FIX_ROOT')
ROOT = Path(explicit_root).resolve() if explicit_root else (
    HERE.parent if (HERE.parent / 'BRIEF.md').exists() and (HERE.parent / 'qtrade').is_dir() else None)
VARIANT = os.environ.get('RECOVERY_VARIANT', 'current')
assert VARIANT in ('current', 'live')
BASELINE = os.environ.get('RECOVERY_BASELINE') == '1'
assert not BASELINE or VARIANT == 'live', 'Read-only baseline gate uses complete live-before trees'
SUFFIX = '-before' if BASELINE else ''
if ROOT is not None:
    SOURCE = ROOT / ('qtrade/src' if VARIANT == 'current' else 'live-source' + SUFFIX)
    SHARED = ROOT / ('shared' if VARIANT == 'current' else 'live-peer' + SUFFIX)
    WIN = ROOT / ('qtrade/winagent/src' if VARIANT == 'current' else 'live-winagent' + SUFFIX + '/src')
else:
    assert VARIANT == 'current' and not BASELINE, 'Live evidence requires explicit RECOVERY_FIX_ROOT'
    SOURCE, WIN = PROJECT / 'src', PROJECT / 'winagent/src'
    assert not (os.environ.get('RECOVERY_RUNTIME_SOURCE') and os.environ.get('RECOVERY_RUNTIME_WHEEL'))
    runtime = os.environ.get('RECOVERY_RUNTIME_SOURCE') or os.environ.get('RECOVERY_RUNTIME_WHEEL')
    if runtime:
        SHARED = Path(runtime).resolve()
    else:
        deps = tomllib.loads((PROJECT / 'pyproject.toml').read_text())['project']['dependencies']
        versions = [match.group(1) for dep in deps
                    if (match := re.fullmatch(r'xunjia-collector-runtime==([0-9.]+)', dep.replace(' ', '')))]
        assert len(versions) == 1, 'Exactly one runtime pin is required'
        SHARED = PROJECT / 'vendor' / ('xunjia_collector_runtime-' + versions[0] + '-py3-none-any.whl')
assert all(path.exists() for path in (SOURCE, SHARED, WIN)), 'Selected source/runtime is missing'
sys.path[:0] = [str(SOURCE), str(SHARED), str(WIN), str(HERE)]

def sources():
    found = {}
    for name, module in list(sys.modules.items()):
        if name.split('.')[0] not in ('qtrade_agent', 'qtrade_winagent', 'relay', 'server'):
            continue
        path = getattr(module, '__file__', None)
        if not path:
            continue
        path = Path(path).resolve()
        assert any(path.is_relative_to(root) for root in (SOURCE, SHARED, WIN)), str(path)
        raw = module.__spec__.loader.get_data(str(path))
        found[name] = {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}
    return found

def pytest_collection_finish(session):
    session.config.recovery_sources = sources()

def pytest_sessionfinish(session, exitstatus):
    before = getattr(session.config, 'recovery_sources', {})
    after = sources()
    changed = [name for name, entry in before.items() if after.get(name) != entry]
    target = os.environ.get('RECOVERY_IMPORT_REPORT')
    if target:
        Path(target).write_text(json.dumps({'variant': VARIANT, 'baseline': BASELINE, 'imports': after,
            'changed_during_run': changed, 'exitstatus': int(exitstatus)}, indent=2))
    assert not changed, 'Source changed during run: ' + repr(changed)

@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('REAL_NETWORK_FORBIDDEN')
    for name in ('connect', 'connect_ex', 'sendto'):
        monkeypatch.setattr(socket.socket, name, forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)
