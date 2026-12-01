"""测试环境守门：采集端 runtime 的导入来源与 Agent 收集完整性。

规格依据：docs/reviews/2026-11-30-full-code-review.md F-20（R8-01、R8-02）。
- 仓库根按 `.codex/PROJECT_CONTEXT.md` 验证入口直接 `python -m pytest`，不设 PYTHONPATH，收集 0 错误；
- 单独收集任一依赖 runtime 的测试文件同样成立，不靠其它目录 conftest 改 sys.path 的副作用；
- `relay`/`server` 实际来自 pyproject 钉住版本对应的 vendor wheel（与 recovery2 来源校验同一口径）。

每个场景都在独立子进程中运行 pytest，进程内插件在收集结束时上报模块来源，不往仓库写探针文件。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

import pytest

PROJECT = Path(__file__).resolve().parents[1]
RUNTIME_MODULES = ("relay", "server")
TOP_LEVEL_RUNTIME_IMPORT = re.compile(r"^(?:from|import)\s+(?:relay|server)\b", re.MULTILINE)

PROBE = r'''
import json, sys
import pytest
report = {}
class Probe:
    def pytest_collection_finish(self, session):
        report["collected"] = len(session.items)
        for name in ("relay", "server", "jks"):
            module = sys.modules.get(name)
            if module is None:
                try:
                    module = __import__(name)
                except Exception as exc:
                    report[name] = {"error": type(exc).__name__ + ": " + str(exc)}
                    continue
            report[name] = {"file": getattr(module, "__file__", None)}
code = pytest.main(json.loads(sys.argv[1]), plugins=[Probe()])
report["exit"] = int(code)
print("QT_PROBE " + json.dumps(report))
'''


def pinned_runtime_wheel() -> Path:
    data = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    versions = [match.group(1) for dep in data["project"]["dependencies"]
                if (match := re.fullmatch(r"xunjia-collector-runtime==([0-9.]+)", dep.replace(" ", "")))]
    assert len(versions) == 1, "pyproject must pin exactly one xunjia-collector-runtime version"
    wheel = PROJECT / "vendor" / f"xunjia_collector_runtime-{versions[0]}-py3-none-any.whl"
    source = data["tool"]["uv"]["sources"]["xunjia-collector-runtime"]["path"]
    assert (PROJECT / source).resolve() == wheel.resolve(), "uv source must point at the pinned vendor wheel"
    assert wheel.is_file(), f"pinned vendor wheel missing: {wheel}"
    return wheel.resolve()


def documented_env() -> dict[str, str]:
    """文档入口的环境：不设 PYTHONPATH，不带任何 runtime/来源覆盖变量。"""
    return {key: value for key, value in os.environ.items()
            if key != "PYTHONPATH" and not key.startswith(("PYTEST_", "RECOVERY_", "BACKLOG_"))}


def run_collection(*targets: str, timeout: int) -> tuple[dict, str]:
    args = ["--collect-only", "-q", "-p", "no:cacheprovider", *targets]
    proc = subprocess.run(
        [sys.executable, "-c", PROBE, json.dumps(args)],
        cwd=PROJECT, env=documented_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )
    lines = [line for line in proc.stdout.splitlines() if line.startswith("QT_PROBE ")]
    assert lines, f"probe produced no report (exit {proc.returncode}):\n{proc.stdout[-3000:]}"
    return json.loads(lines[-1][len("QT_PROBE "):]), proc.stdout


def collection_errors(output: str) -> str:
    keep = [line for line in output.splitlines()
            if line.startswith(("ERROR ", "E   ")) or "error" in line.lower() and "collected" in line.lower()]
    return "\n".join(keep[-60:]) or output[-3000:]


def assert_runtime_from_pinned_wheel(report: dict) -> None:
    wheel = pinned_runtime_wheel()
    for name in RUNTIME_MODULES:
        entry = report.get(name, {})
        assert "file" in entry and entry["file"], f"{name} not importable in the test session: {entry}"
        origin = Path(entry["file"]).resolve()
        assert origin.is_relative_to(wheel), f"{name} loaded from {origin}, expected inside {wheel}"


def runtime_dependent_test_files() -> list[str]:
    found = []
    for path in sorted((PROJECT / "tests").rglob("test_*.py")):
        if path.resolve() == Path(__file__).resolve():
            continue
        if TOP_LEVEL_RUNTIME_IMPORT.search(path.read_text(encoding="utf-8", errors="replace")):
            found.append(path.relative_to(PROJECT).as_posix())
    return found


@pytest.fixture(scope="module")
def full_collection() -> tuple[dict, str]:
    return run_collection(timeout=900)


def test_full_collection_from_repo_root_has_no_collection_errors(full_collection):
    report, output = full_collection
    assert report["exit"] == 0, (
        f"documented entry (repo root, no PYTHONPATH) exit={report['exit']}:\n{collection_errors(output)}")
    assert report["collected"] > 0


def test_full_collection_loads_runtime_from_pinned_vendor_wheel(full_collection):
    report, _ = full_collection
    assert_runtime_from_pinned_wheel(report)


def test_full_collection_session_can_import_jks(full_collection):
    report, _ = full_collection
    assert report.get("jks", {}).get("file"), f"pyjks (pyproject pin) not importable: {report.get('jks')}"


def test_runtime_dependent_test_files_are_discovered():
    files = runtime_dependent_test_files()
    assert any(f.startswith("tests/acceptance/") for f in files)
    assert any(f.count("/") == 1 for f in files), "expect top-level tests/test_*.py importing runtime"


@pytest.mark.parametrize("test_file", runtime_dependent_test_files())
def test_runtime_dependent_file_collects_in_isolation(test_file):
    report, output = run_collection(test_file, timeout=300)
    assert report["exit"] == 0, f"collecting {test_file} alone exit={report['exit']}:\n{collection_errors(output)}"
    assert report["collected"] > 0
    assert_runtime_from_pinned_wheel(report)
