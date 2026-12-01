"""F-20 独立验收:按 `.codex/PROJECT_CONTEXT.md`「验证入口」在 `~/.venvs/qtrade` 里、不设 ``PYTHONPATH`` 跑 Agent 测试。

规格依据(只读):评审报告 F-20 / R8-01 / R8-02 —— 文档命令必须能收集、能单文件定点运行;采集端 runtime
(``relay``/``server``)只能来自 ``pyproject`` 钉住版本对应的 ``vendor`` wheel;recovery2/backlog_recovery 的
显式来源覆盖与来源校验保持原设计;缺依赖时给一行可读原因并非零退出,而不是成片收集错误。

所有被测动作都在子进程里以当前解释器执行(验收护栏只放行它),带超时;子进程环境去掉 ``PYTHONPATH``。
``QTRADE_T1_ACCEPT_ROOT`` 可把被测仓库换成一份拷贝(用来证明修复前副本为红),默认就是本仓库。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(os.environ.get("QTRADE_T1_ACCEPT_ROOT") or Path(__file__).resolve().parents[2]).resolve()
PY = sys.executable

ROOT_FILES = ["tests/test_institution_dual_end.py", "tests/test_xunjia_v22_reply_wire.py",
              "tests/test_org_native_material_developer.py"]
ACCEPTANCE_FILES = ["tests/acceptance/test_xunjia_v22_host.py", "tests/acceptance/test_org_native_identity_contract.py",
                    "tests/acceptance/test_spec_retired_capture_owner_20261102.py"]
RECOVERY2_FILE = "tests/recovery2/test_unknown_core.py"
BACKLOG_FILE = "tests/backlog_recovery/test_backlog_contract.py"
SELECTED = ROOT_FILES + ACCEPTANCE_FILES + [RECOVERY2_FILE, BACKLOG_FILE]

PROBE = r"""
import json, sys, pytest
out, args = sys.argv[1], sys.argv[2:]
class Probe:
    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        rec = {"preloaded": {n: n in sys.modules for n in ("relay", "server", "jks")}}
        import relay, server, jks
        rec["files"] = {n: sys.modules[n].__file__ for n in ("relay", "server", "jks")}
        rec["runtime_modules"] = {k: getattr(m, "__file__", None) for k, m in list(sys.modules.items())
                                  if k.split(".")[0] in ("relay", "server")}
        with open(out, "w") as fh:
            json.dump(rec, fh)
sys.exit(pytest.main(args, plugins=[Probe()]))
"""


def _pinned_wheel(root: Path = ROOT) -> Path:
    deps = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    pins = [m.group(1) for d in deps if (m := re.fullmatch(r"xunjia-collector-runtime==([0-9.]+)", d.replace(" ", "")))]
    assert len(pins) == 1, pins
    return root / "vendor" / f"xunjia_collector_runtime-{pins[0]}-py3-none-any.whl"


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k != "PYTHONPATH" and not k.startswith(("RECOVERY_", "BACKLOG_", "QTRADE_T1_"))}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def _run(argv: list[str], *, cwd: Path = ROOT, timeout: int = 300, python: str = PY, **extra: str):
    return subprocess.run([python, *argv], cwd=cwd, env=_env(**extra), capture_output=True, text=True,
                          errors="replace", timeout=timeout)


def _pytest(args: list[str], **kw):
    return _run(["-m", "pytest", "-p", "no:cacheprovider", *args], **kw)


def _probe(tmp_path: Path, args: list[str], *, python: str = PY, **extra: str):
    report = tmp_path / "probe.json"
    proc = _run(["-c", PROBE, str(report), "-p", "no:cacheprovider", "-q", *args], python=python, **extra)
    return proc, (json.loads(report.read_text()) if report.is_file() else None)


def _under(path: str | None, base: Path) -> bool:
    return path is not None and os.path.realpath(path).startswith(os.path.realpath(base) + os.sep)


def _tail(proc) -> str:
    return (proc.stdout + proc.stderr)[-3000:]


def _collected_per_file(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in text.splitlines():
        if "::" in line and not line.startswith(("ERROR", "FAILED")):
            path = line.split("::", 1)[0]
            counts[path] = counts.get(path, 0) + 1
    return counts


@pytest.fixture(scope="module")
def full_collect():
    return _pytest(["--collect-only", "-q"], timeout=600)


# ---------------------------------------------------------------- 1. 文档命令全量收集
def test_documented_full_collect_has_zero_errors(full_collect):
    out = full_collect.stdout + full_collect.stderr
    assert full_collect.returncode == 0, _tail(full_collect)
    assert "error collecting" not in out.lower() and "Interrupted" not in out, _tail(full_collect)
    summary = [l for l in out.splitlines() if re.search(r"\d+ tests? collected", l)]
    assert summary and not re.search(r"\berrors?\b", summary[-1]), summary
    assert int(re.search(r"(\d+) tests? collected", summary[-1]).group(1)) > 1000, summary


# ---------------------------------------------------------------- 2. 单文件收集、运行、来源
@pytest.mark.parametrize("rel", SELECTED)
def test_single_file_collects_alone_like_in_full_run(rel, full_collect):
    proc = _pytest(["--collect-only", "-q", rel])
    assert proc.returncode == 0, _tail(proc)
    alone = _collected_per_file(proc.stdout).get(rel, 0)
    assert alone > 0, _tail(proc)
    assert alone == _collected_per_file(full_collect.stdout).get(rel), (rel, alone)


@pytest.mark.parametrize("rel", SELECTED)
def test_single_file_runs_alone_with_runtime_from_pinned_wheel(rel, tmp_path):
    proc, rec = _probe(tmp_path, [rel])
    assert proc.returncode == 0, _tail(proc)
    assert re.search(r"\d+ passed", proc.stdout) and not re.search(r"\d+ (failed|errors?)", proc.stdout), _tail(proc)
    assert any(rec["preloaded"].values()), (rel, "file never loaded relay/server/jks", rec["preloaded"])
    wheel = _pinned_wheel()
    assert wheel.is_file(), wheel
    assert _under(rec["files"]["relay"], wheel) and _under(rec["files"]["server"], wheel), rec["files"]
    stray = {k: v for k, v in rec["runtime_modules"].items() if v and not _under(v, wheel)}
    assert not stray, stray
    assert rec["files"]["jks"] and "site-packages" in rec["files"]["jks"], rec["files"]["jks"]


# ---------------------------------------------------------------- 3. recovery2 / backlog 的覆盖与来源校验
@pytest.fixture()
def alt_wheel(tmp_path) -> Path:
    alt = tmp_path / "alt" / _pinned_wheel().name
    alt.parent.mkdir()
    shutil.copyfile(_pinned_wheel(), alt)
    return alt


def test_recovery2_runtime_wheel_override_still_wins(tmp_path, alt_wheel):
    report = tmp_path / "imports.json"
    proc, rec = _probe(tmp_path, [RECOVERY2_FILE], RECOVERY_RUNTIME_WHEEL=str(alt_wheel),
                       RECOVERY_IMPORT_REPORT=str(report))
    assert proc.returncode == 0, _tail(proc)
    assert _under(rec["files"]["relay"], alt_wheel) and _under(rec["files"]["server"], alt_wheel), rec["files"]
    imports = json.loads(report.read_text())["imports"]
    runtime = {k: v["path"] for k, v in imports.items() if k.split(".")[0] in ("relay", "server")}
    assert runtime and all(_under(p, alt_wheel) for p in runtime.values()), runtime


def test_recovery2_runtime_source_override_still_wins(tmp_path):
    src = tmp_path / "runtime-src"
    with zipfile.ZipFile(_pinned_wheel()) as zf:
        zf.extractall(src)
    proc, rec = _probe(tmp_path, [RECOVERY2_FILE], RECOVERY_RUNTIME_SOURCE=str(src))
    assert proc.returncode == 0, _tail(proc)
    assert _under(rec["files"]["relay"], src) and _under(rec["files"]["server"], src), rec["files"]


def test_recovery2_override_holds_when_mixed_with_root_tests(tmp_path, alt_wheel):
    proc, rec = _probe(tmp_path, [ROOT_FILES[0], RECOVERY2_FILE], RECOVERY_RUNTIME_WHEEL=str(alt_wheel))
    assert proc.returncode == 0, _tail(proc)
    stray = {k: v for k, v in rec["runtime_modules"].items() if v and not _under(v, alt_wheel)}
    assert rec["runtime_modules"] and not stray, stray


def test_recovery2_missing_override_target_is_rejected(tmp_path):
    proc = _pytest(["-q", RECOVERY2_FILE], RECOVERY_RUNTIME_WHEEL=str(tmp_path / "absent.whl"))
    assert proc.returncode != 0
    assert "Selected source/runtime is missing" in proc.stdout + proc.stderr, _tail(proc)


def test_recovery2_source_check_still_rejects_foreign_runtime(tmp_path, alt_wheel):
    code = ("import sys, pytest; sys.path.insert(0, sys.argv[1]); import relay, server; "
            "sys.exit(pytest.main(['-p', 'no:cacheprovider', '-q', sys.argv[2]]))")
    proc = _run(["-c", code, str(alt_wheel), RECOVERY2_FILE])
    assert proc.returncode != 0, _tail(proc)
    assert str(alt_wheel) in proc.stdout + proc.stderr, _tail(proc)


def test_backlog_runtime_zip_override_still_wins(tmp_path, alt_wheel):
    report = tmp_path / "backlog.json"
    proc, rec = _probe(tmp_path, [BACKLOG_FILE], BACKLOG_RUNTIME_ZIP=str(alt_wheel), BACKLOG_IMPORT_REPORT=str(report))
    assert proc.returncode == 0, _tail(proc)
    assert _under(rec["files"]["relay"], alt_wheel), rec["files"]
    data = json.loads(report.read_text())
    assert data["runtime"] == str(alt_wheel.resolve()) and data["unchanged_during_run"], data


# ---------------------------------------------------------------- 4. venv 状态与缺依赖
def test_documented_venv_does_not_install_collector_runtime(tmp_path):
    code = ("import importlib.metadata as md, importlib.util as u, sys\n"
            "try:\n md.distribution('xunjia-collector-runtime'); print('INSTALLED')\n"
            "except md.PackageNotFoundError: print('ABSENT')\n"
            "print(u.find_spec('relay') is None, u.find_spec('server') is None)")
    proc = _run(["-I", "-c", code], cwd=tmp_path)
    assert proc.returncode == 0, _tail(proc)
    assert proc.stdout.split() == ["ABSENT", "True", "True"], proc.stdout


def _site_packages() -> Path:
    found = [Path(p) for p in sys.path if p.endswith("site-packages") and Path(p).is_dir()
             and Path(p).resolve().is_relative_to(Path(sys.prefix).resolve())]
    assert found, sys.path
    return found[0]


@pytest.fixture(scope="module")
def venv_without_pyjks(tmp_path_factory) -> str:
    """/tmp 下的临时 venv:逐项软链当前 venv 的 site-packages,唯独不带 pyjks;对原 venv 只读。"""
    target = tmp_path_factory.mktemp("venv-nojks") / "venv"
    proc = subprocess.run([PY, "-m", "venv", "--without-pip", str(target)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    src = _site_packages()
    dst = next((target / "lib").glob("python3*/site-packages"))
    for entry in src.iterdir():
        name = entry.name.lower()
        if name == "jks" or name.startswith(("pyjks", "_virtualenv")) or name == "__pycache__":
            continue
        (dst / entry.name).symlink_to(entry)
    return str(target / "bin" / "python")


def _assert_readable_single_reason(proc, needle: str) -> None:
    out = proc.stdout + proc.stderr
    assert proc.returncode not in (0, 5), _tail(proc)
    assert "error collecting" not in out.lower() and "Traceback" not in out, _tail(proc)
    assert not re.search(r"\d+ errors?", out), _tail(proc)
    assert [l for l in out.splitlines() if needle in l], _tail(proc)
    assert len([l for l in out.splitlines() if l.strip()]) <= 20, _tail(proc)


def test_missing_pyjks_full_collect_fails_with_one_readable_reason(venv_without_pyjks):
    probe = _run(["-c", "import importlib.util as u; print(u.find_spec('jks') is None)"], python=venv_without_pyjks)
    assert probe.stdout.strip() == "True", _tail(probe)
    proc = _pytest(["--collect-only", "-q"], python=venv_without_pyjks, timeout=600)
    _assert_readable_single_reason(proc, "jks")


def test_missing_pyjks_single_file_fails_with_one_readable_reason(venv_without_pyjks):
    proc = _pytest(["-q", ROOT_FILES[2]], python=venv_without_pyjks)
    _assert_readable_single_reason(proc, "jks")


@pytest.fixture(scope="module")
def root_without_wheel(tmp_path_factory) -> Path:
    """被测仓库的最小拷贝(pyproject、src、tests、winagent/src、vendor),唯独不带钉住的 runtime wheel。"""
    copy = tmp_path_factory.mktemp("nowheel") / "repo"
    ignore = shutil.ignore_patterns("__pycache__", ".pytest_cache")
    copy.mkdir()
    shutil.copyfile(ROOT / "pyproject.toml", copy / "pyproject.toml")
    for rel in ("src", "tests", "winagent/src"):
        shutil.copytree(ROOT / rel, copy / rel, ignore=ignore, symlinks=True)
    shutil.copytree(ROOT / "vendor", copy / "vendor", ignore=shutil.ignore_patterns(_pinned_wheel().name))
    return copy


def test_missing_runtime_wheel_full_collect_fails_with_one_readable_reason(root_without_wheel):
    assert not _pinned_wheel(root_without_wheel).exists()
    proc = _pytest(["--collect-only", "-q"], cwd=root_without_wheel, timeout=600)
    _assert_readable_single_reason(proc, _pinned_wheel(root_without_wheel).name)
