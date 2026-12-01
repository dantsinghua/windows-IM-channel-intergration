"""Pester 入口退出码门：run-pester.ps1 只有整体 Result 为 Passed 时才能退出 0。

规格依据：docs/reviews/2026-11-30-full-code-review.md F-21（R8-03）。
发现期失败（解析错误、Describe 体内抛错、-ForEach 数据抛错）只计入失败容器，
AfterAll 失败只计入失败块；两者都不进 FailedCount，入口仍须以非零退出并说明失败容器。

只用入口已有的 -Path 参数指向系统临时目录里本测试生成的合成用例，
不跑仓库里的任何 Pester 用例；临时目录在 PowerShell 侧 finally 中按精确路径清理。
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / "installer/tests/run-pester.ps1"
POWERSHELL = shutil.which("powershell.exe")
TEMP_PREFIX = "qtpester-exitgate-"

GOOD = "Describe 'exitgate good' { It 'passes' { 1 | Should -Be 1 } }\n"
FAILING_IT = "Describe 'exitgate failing' { It 'fails' { 1 | Should -Be 2 } }\n"
PARSE_ERROR = "Describe 'exitgate parse' { It 'never' { 1 | Should -Be 1 \n"
DESCRIBE_THROW = "Describe 'exitgate discovery' { throw 'QT_DISCOVERY_BOOM'; It 'never' { 1 | Should -Be 1 } }\n"
FOREACH_THROW = ("Describe 'exitgate foreach' { It 'case <_>' -ForEach @(& { throw 'QT_FOREACH_BOOM' }) "
                 "{ 1 | Should -Be 1 } }\n")
AFTERALL_THROW = "Describe 'exitgate afterall' { AfterAll { throw 'QT_AFTERALL_BOOM' }; It 'ok' { 1 | Should -Be 1 } }\n"

pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="run-pester.ps1 gate needs Windows powershell.exe")


def winpath(path: Path) -> str:
    p = str(path.resolve())
    if os.name == "nt":
        return p
    assert p.startswith("/mnt/") and p[6] == "/", "run-pester.ps1 must be Windows-visible"
    return p[5].upper() + ":\\" + p[7:].replace("/", "\\")


def powershell(script: str, *, timeout: int) -> str:
    assert script.isascii(), "Windows inline scripts must remain ASCII"
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
    )
    return proc.stdout.decode("utf-8", errors="replace")


@pytest.fixture(scope="module", autouse=True)
def pester5_available():
    out = powershell(
        "$ok = (@(Get-Module -ListAvailable -Name Pester | Where-Object { $_.Version.Major -ge 5 }).Count -gt 0) -or "
        "(Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'QTradeInstallerTests\\pester\\Pester.psd1'))\n"
        "Write-Output ('QT_PESTER5 ' + $ok)\n", timeout=60)
    if "QT_PESTER5 True" not in out:
        pytest.skip("no Pester 5 installed or cached; run-pester.ps1 -Bootstrap is out of scope here")


def run_entry(files: dict[str, str]) -> tuple[int, list[str]]:
    """在系统临时目录写入合成用例，调用 run-pester.ps1 -Path <该目录>，返回入口退出码与输出行。"""
    assert all(name.isascii() and content.isascii() for name, content in files.items())
    assert not any("container" in name.lower() for name in files), "file names must not pre-satisfy the output check"
    payload = json.dumps({name: base64.b64encode(content.encode("ascii")).decode("ascii")
                          for name, content in files.items()})
    script = f"""
$ErrorActionPreference = 'Stop'
$runner = '{winpath(RUNNER)}'
$files = ConvertFrom-Json '{payload}'
$tmp = [IO.Path]::GetTempPath()
$root = Join-Path $tmp ('{TEMP_PREFIX}' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $root | Out-Null
try {{
    foreach ($p in $files.PSObject.Properties) {{
        $text = [Text.Encoding]::ASCII.GetString([Convert]::FromBase64String($p.Value))
        [IO.File]::WriteAllText((Join-Path $root $p.Name), $text, [Text.Encoding]::ASCII)
    }}
    $ErrorActionPreference = 'Continue'
    $out = @(& powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $runner -Path $root 2>&1 |
        ForEach-Object {{ "$_" }})
    $code = $LASTEXITCODE
    foreach ($line in $out) {{ Write-Output ('QT_OUT ' + $line) }}
    Write-Output ('QT_RUNNER_EXIT ' + $code)
}} finally {{
    $leaf = Split-Path -Leaf $root
    if ($root.StartsWith($tmp) -and $leaf.StartsWith('{TEMP_PREFIX}') -and (Test-Path -LiteralPath $root)) {{
        Remove-Item -LiteralPath $root -Recurse -Force
    }}
}}
"""
    out = powershell(script, timeout=240)
    codes = re.findall(r"^QT_RUNNER_EXIT (-?\d+)\s*$", out, re.MULTILINE)
    assert codes, f"driver did not report the entry exit code:\n{out[-4000:]}"
    lines = [line[len("QT_OUT "):].rstrip("\r") for line in out.splitlines() if line.startswith("QT_OUT ")]
    text = "\n".join(lines)
    assert re.search(r"\bPester 5\.\d", text) or "Tests completed in" in text, (
        f"entry never ran Pester 5 (precondition, not the defect under test):\n{text[-4000:]}")
    return int(codes[-1]), lines


def tail(lines: list[str]) -> str:
    return "\n".join(lines[-25:])


def test_all_passing_run_exits_zero():
    code, lines = run_entry({"ExitGateGood.Tests.ps1": GOOD})
    assert code == 0, tail(lines)


def test_failing_test_case_exits_nonzero():
    code, lines = run_entry({"ExitGateGood.Tests.ps1": GOOD, "ExitGateFailingIt.Tests.ps1": FAILING_IT})
    assert code != 0, tail(lines)


@pytest.mark.parametrize("bad_name, bad_content", [
    ("ExitGateParseError.Tests.ps1", PARSE_ERROR),
    ("ExitGateDescribeThrow.Tests.ps1", DESCRIBE_THROW),
    ("ExitGateForEachThrow.Tests.ps1", FOREACH_THROW),
], ids=["parse-error", "describe-throw", "foreach-throw"])
def test_discovery_failure_exits_nonzero(bad_name, bad_content):
    code, lines = run_entry({"ExitGateGood.Tests.ps1": GOOD, bad_name: bad_content})
    assert code != 0, f"container {bad_name} failed in discovery but entry exited {code}:\n{tail(lines)}"


def test_discovery_failure_names_each_failed_container():
    bad = {"ExitGateParseError.Tests.ps1": PARSE_ERROR, "ExitGateDescribeThrow.Tests.ps1": DESCRIBE_THROW}
    _, lines = run_entry({"ExitGateGood.Tests.ps1": GOOD, **bad})
    for name in bad:
        named = [line for line in lines if "container" in line.lower() and name.lower() in line.lower()]
        assert named, f"no output line marks {name} as a failed container:\n{tail(lines)}"
    assert not any("container" in line.lower() and "exitgategood" in line.lower() for line in lines), tail(lines)


def test_block_failure_without_failed_tests_exits_nonzero():
    code, lines = run_entry({"ExitGateGood.Tests.ps1": GOOD, "ExitGateAfterAll.Tests.ps1": AFTERALL_THROW})
    assert code != 0, f"AfterAll failed (Result != Passed) but entry exited {code}:\n{tail(lines)}"
