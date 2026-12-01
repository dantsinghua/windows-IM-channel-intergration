"""The default Agent and WinAgent suites protect the host before test code runs."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

PROBE = """
import socket
import subprocess
import sys

def test_swallowed_host_command():
    try:
        sys.audit("subprocess.Popen", "fixture-host-command", ["fixture-host-command"], None, None)
    except RuntimeError:
        pass

def test_swallowed_host_socket():
    with socket.socket() as sock:
        try:
            sys.audit("socket.connect", sock, ("127.0.0.1", 18610))
        except RuntimeError:
            pass

def test_swallowed_protected_path():
    try:
        sys.audit("open", "C:/ProgramData/QTrade/fixture-does-not-exist", "r", 0)
    except RuntimeError:
        pass

def test_local_fixture():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with socket.create_connection(listener.getsockname(), timeout=1) as peer:
            assert peer.getpeername() == listener.getsockname()

def test_exact_synthetic_script(tmp_path, allow_synthetic_python_script):
    script = tmp_path / "flood.py"
    script.write_text("print('synthetic')", encoding="ascii")
    argv = allow_synthetic_python_script(script)
    sys.audit("subprocess.Popen", None, subprocess.list2cmdline(argv), str(tmp_path), None)

def test_swallowed_synthetic_script_change(tmp_path, allow_synthetic_python_script):
    script = tmp_path / "flood.py"
    script.write_text("print('synthetic')", encoding="ascii")
    argv = allow_synthetic_python_script(script)
    script.write_text("print('changed')", encoding="ascii")
    try:
        sys.audit("subprocess.Popen", sys.executable, argv, str(tmp_path), None)
    except RuntimeError:
        pass

def test_swallowed_synthetic_inline_command(tmp_path, allow_synthetic_python_script):
    script = tmp_path / "flood.py"
    script.write_text("print('synthetic')", encoding="ascii")
    allow_synthetic_python_script(script)
    try:
        sys.audit("subprocess.Popen", sys.executable, [sys.executable, "-c", "pass"], str(tmp_path), None)
    except RuntimeError:
        pass
"""


@pytest.mark.parametrize("suite", [Path("tests"), Path("winagent/tests")], ids=["agent", "winagent"])
def test_default_guard_fails_swallowed_host_operations_and_allows_owned_loopback(tmp_path, suite):
    test_root = tmp_path / suite
    test_root.mkdir(parents=True)
    (tmp_path / "tests").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    (tmp_path / "vendor").mkdir()
    for wheel in (ROOT / "vendor").glob("xunjia_collector_runtime-*.whl"):
        shutil.copyfile(wheel, tmp_path / "vendor" / wheel.name)
    shared = ROOT / "tests" / "_qtrade_host_isolation.py"
    if shared.is_file():
        shutil.copyfile(shared, tmp_path / "tests" / shared.name)
    shutil.copyfile(ROOT / suite / "conftest.py", test_root / "conftest.py")
    (test_root / "test_synthetic_host.py").write_text(PROBE, encoding="utf-8")
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join(map(str, (ROOT / "src", ROOT / "winagent" / "src"))))
    run = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-vv", "-rA", "-p", "no:cacheprovider",
         "--rootdir", str(tmp_path), str(test_root / "test_synthetic_host.py")],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=45,
    )
    assert run.returncode == 1, run.stdout + run.stderr
    failed = [line for line in run.stdout.splitlines() if line.startswith("FAILED ")]
    for name in ("host_command", "host_socket", "protected_path", "synthetic_script_change", "synthetic_inline_command"):
        assert any(f"::test_swallowed_{name}" in line for line in failed), run.stdout
    assert "2 passed" in run.stdout and "5 failed" in run.stdout
    assert "[宿主隔离]" in run.stdout
