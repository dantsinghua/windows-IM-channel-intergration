"""W1: a signaled process handle remains exit evidence after metadata disappears.

The boundary matches the independent Windows owned-child probe, not a mocked
ticket state machine. Existing ticket tests cover authorization and CAS.
"""
from types import SimpleNamespace

import pytest

from qtrade_winagent.cleanup import CleanupManager


TARGET = {"pid": 7001, "created": "synthetic-generation", "sid": "S-1-5-21-1-2-3-1001",
          "session_id": 7, "exe": "c:\\owned\\chatlog.exe", "mode": "server",
          "resource_id": "owned-resource", "work_dir": "c:\\owned\\work", "sha256": "a" * 64}


class ProcessBoundary:
    def __init__(self, state):
        self.state = state
        self.terminated = 0
        self.closed = 0

    def open_process(self, pid):
        assert pid == TARGET["pid"]
        return SimpleNamespace(pid=pid)

    def identity(self, handle):
        if self.state in ("exited-no-metadata", "running-unknown"):
            raise OSError("process parameters or acquisition record unavailable")
        return {**TARGET, "created": "different-live-generation"}

    def wait_exit(self, handle, timeout_s):
        return self.state == "exited-no-metadata"

    def terminate(self, handle):
        self.terminated += 1
        raise AssertionError("No tested scenario authorizes termination")

    def close(self, handle):
        self.closed += 1


@pytest.mark.parametrize("branch", ["local-completion", "worker"])
@pytest.mark.parametrize("state", ["exited-no-metadata", "running-unknown", "running-reused-pid"])
def test_cleanup_uses_positive_exit_signal_without_treating_metadata_errors_as_exit(branch, state):
    manager = object.__new__(CleanupManager)
    native = manager.native = ProcessBoundary(state)
    ticket = {"target": dict(TARGET), "owner_process_identity": {"sid": TARGET["sid"], "session_id": 7}}
    try:
        done = manager._exit_observed(TARGET) if branch == "local-completion" else manager._execute(ticket)[0]
    except OSError:
        done = False
    assert done is (state == "exited-no-metadata")
    assert native.terminated == 0
    assert native.closed == 1
