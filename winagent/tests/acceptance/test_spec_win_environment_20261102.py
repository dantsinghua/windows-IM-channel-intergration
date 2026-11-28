"""R6-120 W2/W3/W4: offline discovery, incomplete scans and bounded log failure."""
import builtins
import json
from types import SimpleNamespace

import pytest

from qtrade_winagent import tempvol
from qtrade_winagent.win import wechat as native
from tests.test_wsl_discovery_portability import user_agent


def interface(name, ip, *, state="UP", flags=None):
    return {"ifname": name, "operstate": state, "flags": ["UP", "LOWER_UP"] if flags is None else flags,
            "addr_info": [{"family": "inet", "local": ip, "scope": "global"}]}


@pytest.mark.parametrize("state", ["UP", "UNKNOWN"])
async def test_offline_nat_selects_only_managed_primary_interface(rig, monkeypatch, state):
    rows = [interface("docker0", "172.17.0.1"), interface("tun0", "10.0.0.1"),
            interface("eth0", "172.20.16.4", state=state)]
    ua = user_agent(rig, monkeypatch, routes=[], addresses=rows)
    assert await ua._wsl_network({}) == {"guest_ip": "172.20.16.4"}
    assert all(call.args[0] == rig.deps.cfg.wsl.distro for call in rig.wsl.exec.call_args_list)


@pytest.mark.parametrize("rows", [
    [interface("docker0", "172.17.0.1")], [interface("tun0", "10.0.0.1")],
    [interface("eth1", "172.20.16.4")], [interface("eth0", "172.20.16.4", state="DOWN")],
    [interface("eth0", "172.20.16.4", state="UNKNOWN", flags=[])],
    [interface("eth0", "172.20.16.4"), interface("eth0", "172.20.16.5")],
])
async def test_offline_network_does_not_guess_or_trust_down_interfaces(rig, monkeypatch, rows):
    ua = user_agent(rig, monkeypatch, routes=[], addresses=rows)
    assert await ua._wsl_network({}) == {"guest_ip": None}


@pytest.mark.parametrize("rows", [
    [interface("eth0", "172.20.16.4", state="DOWN")],
    [interface("tun0", "10.0.0.1")],
])
async def test_default_route_address_must_still_match_live_interface(rig, monkeypatch, rows):
    ua = user_agent(rig, monkeypatch, routes=[{"dev": "eth0"}], addresses=rows)
    assert await ua._wsl_network({}) == {"guest_ip": None}


def isolated_backend(tmp_path, monkeypatch):
    monkeypatch.setattr(tempvol, "user_temp_dir", lambda: str(tmp_path / "temp"))
    monkeypatch.setattr(tempvol, "sample", lambda *args: {"volume": "fixture", "free_bytes": 1})
    backend = native.WinWeChat(chatlog_dir=str(tmp_path / "pkg"),
                              chatlog_work_dir=str(tmp_path / "work"), temp_dir=str(tmp_path / "temp"))
    monkeypatch.setattr(backend, "_counted_instance_names", lambda: ["mine"])
    return backend


def test_unreadable_copy_directory_is_not_reported_as_complete_zero(tmp_path, monkeypatch):
    backend = isolated_backend(tmp_path, monkeypatch)

    def denied(path):
        raise PermissionError("synthetic denied")

    monkeypatch.setattr(native.os, "scandir", denied)
    facts = backend.chatlog_recycle_facts()
    assert facts.get("scan_complete") is False
    assert facts.get("scan_errors", 0) > 0
    result = native.sweep_instance_copies(str(tmp_path), ["mine"], budget_s=1)
    assert result["complete"] is False and result["failed"] > 0


def test_missing_copy_directory_is_a_known_empty_scan(tmp_path, monkeypatch):
    backend = isolated_backend(tmp_path, monkeypatch)
    facts = backend.chatlog_recycle_facts()
    assert facts["copy_bytes"] == 0 and facts["copy_files"] == 0
    assert facts.get("scan_complete") is True and facts.get("scan_errors") == 0


class Entries:
    def __init__(self, entries, failure=None):
        self.entries, self.failure = entries, failure

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        yield from self.entries
        if self.failure:
            raise self.failure


def entry(path, *, bad=False):
    def stat(**kwargs):
        if bad:
            raise PermissionError("synthetic stat failure")
        return SimpleNamespace(st_size=7)
    return SimpleNamespace(name=path.name, path=str(path), is_symlink=lambda: False,
                           is_file=lambda **kwargs: True, stat=stat)


@pytest.mark.parametrize("failure_kind", ["iterate", "stat"])
def test_partial_scan_retains_known_lower_bound_and_incomplete_fact(tmp_path, monkeypatch, failure_kind):
    backend = isolated_backend(tmp_path, monkeypatch)
    items = [entry(tmp_path / "mine_+known.db")]
    failure = None
    if failure_kind == "stat":
        items.append(entry(tmp_path / "mine_+unknown.db", bad=True))
    else:
        failure = OSError("synthetic directory iterator failure")
    monkeypatch.setattr(native.os, "scandir", lambda path: Entries(items, failure))
    facts = backend.chatlog_recycle_facts()
    assert facts["copy_bytes"] == 7 and facts["copy_files"] == 1
    assert facts.get("scan_complete") is False and facts.get("scan_errors", 0) > 0


def test_scan_time_is_included_in_sweep_budget(tmp_path, monkeypatch):
    clock = [0.0]
    visited = []

    class SlowEntries(Entries):
        def __iter__(self):
            for number in range(100):
                clock[0] += 1
                visited.append(number)
                yield entry(tmp_path / f"mine_+{number}.db")

    monkeypatch.setattr(native.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(native.os, "scandir", lambda path: SlowEntries([]))
    monkeypatch.setattr(native.os, "unlink", lambda path: pytest.fail("scan consumed deletion budget"))
    result = native.sweep_instance_copies(str(tmp_path), ["mine"], budget_s=2)
    assert result["complete"] is False and len(visited) <= 3


@pytest.mark.parametrize("failure", [PermissionError("synthetic locked"), OSError(28, "synthetic full")])
def test_rotation_failure_preserves_active_bytes_and_discards_new_output(tmp_path, monkeypatch, failure):
    path = tmp_path / "active.log"
    original = b"old-data"
    path.write_bytes(original)
    clock = [0.0]
    calls = []

    def blocked_replace(*args):
        calls.append(args)
        raise failure

    monkeypatch.setattr(native.os, "replace", blocked_replace)
    monkeypatch.setattr(native.time, "monotonic", lambda: clock[0])
    sink = native._LogSink(str(path), max_bytes=len(original), backups=2)
    for _ in range(100):
        sink.write(b"new")
    sink.close()
    assert path.read_bytes() == original
    assert len(calls) == 1, "failed rotation must be throttled for five seconds"


def test_rotation_failure_can_retry_after_deadline_without_truncating_old_log(tmp_path, monkeypatch):
    path = tmp_path / "active.log"
    path.write_bytes(b"12345678")
    clock = [0.0]
    real_replace = native.os.replace
    attempts = []

    def replace(src, dest):
        attempts.append((src, dest))
        if len(attempts) == 1:
            raise PermissionError("synthetic first failure")
        return real_replace(src, dest)

    monkeypatch.setattr(native.os, "replace", replace)
    monkeypatch.setattr(native.time, "monotonic", lambda: clock[0])
    sink = native._LogSink(str(path), max_bytes=8, backups=2)
    sink.write(b"discard")
    assert path.read_bytes() == b"12345678"
    clock[0] = 5.1
    sink.write(b"new")
    sink.close()
    assert path.read_bytes() == b"new"
    assert (tmp_path / "active.log.1").read_bytes() == b"12345678"


def test_existing_oversized_log_never_grows_if_rotation_remains_blocked(tmp_path, monkeypatch):
    path = tmp_path / "active.log"
    original = b"old\n" * 16
    path.write_bytes(original)

    def blocked(*args):
        raise PermissionError("synthetic locked")

    monkeypatch.setattr(native.os, "replace", blocked)
    assert native.rotate_oversized_log(str(path), 8, 2) is False
    sink = native._LogSink(str(path), max_bytes=8, backups=2)
    sink.write(b"output")
    sink.close()
    assert path.read_bytes() == original


def test_initial_open_failure_keeps_draining_and_uses_bounded_retry(tmp_path, monkeypatch):
    path = tmp_path / "active.log"
    clock = [0.0]
    calls = []
    real_open = builtins.open

    def open_file(file, *args, **kwargs):
        if str(file) == str(path):
            calls.append(clock[0])
            raise OSError(28, "synthetic full")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_file)
    monkeypatch.setattr(native.time, "monotonic", lambda: clock[0])
    sink = native._LogSink(str(path), max_bytes=8, backups=2)
    for _ in range(100):
        sink.write(b"data")
    assert calls == [0.0]
    clock[0] = 5.1
    sink.write(b"data")
    sink.close()
    assert calls == [0.0, 5.1]
