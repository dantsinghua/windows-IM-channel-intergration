"""F-21 independent acceptance: the official Pester entry ``run-pester.ps1`` must not report green when a test
container fails outside of ordinary ``It`` failures (parse error, discovery throw, ``-ForEach`` data throw,
BeforeAll/AfterAll failure), must name the failed container, and must still exit 0 when everything passes.

Spec source (read-only): review report F-21 / R8-03. Only synthetic ASCII ``*.Tests.ps1`` files created in the
Windows temp directory are run; no repository Pester suite is executed. ``QTRADE_T1_PESTER_RUNNER`` may point at a
different copy of the entry (used to prove the pre-fix copy is red); default is the entry next to this file.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

POWERSHELL = shutil.which("powershell.exe")
RUNNER = Path(os.environ.get("QTRADE_T1_PESTER_RUNNER") or Path(__file__).with_name("run-pester.ps1")).resolve()

pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="needs Windows powershell.exe (Windows or WSL interop)")

PASS = "Describe 'T1Pass' {\n    It 'one' { 1 | Should -Be 1 }\n    It 'two' { 'x' | Should -Be 'x' }\n}\n"

# case name -> (files under the case directory, run -Path on the directory instead of the single file, expect red,
#               files that must be named as failed)
CASES = {
    "syntax_error": ({"Syntax.Tests.ps1": "Describe 'T1Syntax' {\n    It 'never' { 1 | Should -Be 1 }\n"},
                     False, True, ["Syntax.Tests.ps1"]),
    "toplevel_throw": ({"TopLevel.Tests.ps1": "throw 'T1ACC-TOPLEVEL'\n" + PASS}, False, True, ["TopLevel.Tests.ps1"]),
    "describe_body_throw": ({"DescribeBody.Tests.ps1":
                             "Describe 'T1Body' {\n    throw 'T1ACC-DESCRIBE'\n    It 'a' { 1 | Should -Be 1 }\n}\n"},
                            False, True, ["DescribeBody.Tests.ps1"]),
    "foreach_data_throw": ({"ForEachData.Tests.ps1":
                            "Describe 'T1Data' {\n    It 'case <_>' -ForEach @(& { throw 'T1ACC-FOREACH' }) {\n"
                            "        $_ | Should -Not -BeNullOrEmpty\n    }\n    It 'ok' { 1 | Should -Be 1 }\n}\n"},
                           False, True, ["ForEachData.Tests.ps1"]),
    "beforeall_fail": ({"BeforeAll.Tests.ps1":
                        "Describe 'T1Before' {\n    BeforeAll { throw 'T1ACC-BEFOREALL' }\n"
                        "    It 'a' { 1 | Should -Be 1 }\n}\n"}, False, True, ["BeforeAll.Tests.ps1"]),
    "afterall_fail": ({"AfterAll.Tests.ps1":
                       "Describe 'T1After' {\n    AfterAll { throw 'T1ACC-AFTERALL' }\n"
                       "    It 'a' { 1 | Should -Be 1 }\n}\n"}, False, True, ["AfterAll.Tests.ps1"]),
    "ordinary_fail": ({"Ordinary.Tests.ps1":
                       "Describe 'T1Ordinary' {\n    It 'bad' { 1 | Should -Be 2 }\n    It 'good' { 1 | Should -Be 1 }\n}\n"},
                      False, True, ["Ordinary.Tests.ps1"]),
    "all_pass": ({"AllPass.Tests.ps1": PASS}, False, False, []),
    "pass_with_skip": ({"Skip.Tests.ps1": "Describe 'T1Skip' {\n    It 'a' { 1 | Should -Be 1 }\n"
                                          "    It 'b' -Skip { 1 | Should -Be 2 }\n}\n"}, False, False, []),
    "dir_good_and_broken": ({"Good.Tests.ps1": PASS,
                             "Broken.Tests.ps1": "Describe 'T1Broken' {\n    It 'never' { 1 | Should -Be 1 }\n"},
                            True, True, ["Broken.Tests.ps1"]),
    "dir_all_pass": ({"GoodA.Tests.ps1": PASS, "GoodB.Tests.ps1": PASS.replace("T1Pass", "T1PassB")}, True, False, []),
}

DRIVER = r"""
$ErrorActionPreference = 'Stop'
$runner = '__RUNNER__'
$cases = (ConvertFrom-Json '__CASES__')
$root = Join-Path ([IO.Path]::GetTempPath()) ('qtrade-t1acc-pester-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $root | Out-Null
$created = New-Object System.Collections.ArrayList
$results = @{}
try {
    foreach ($case in $cases.PSObject.Properties) {
        $dir = Join-Path $root $case.Name
        New-Item -ItemType Directory -Path $dir | Out-Null
        [void]$created.Add($dir)
        foreach ($f in $case.Value.files.PSObject.Properties) {
            $p = Join-Path $dir $f.Name
            [IO.File]::WriteAllText($p, $f.Value, (New-Object System.Text.ASCIIEncoding))
            [void]$created.Add($p)
        }
        $target = $dir
        if (-not $case.Value.dir) { $target = Join-Path $dir (@($case.Value.files.PSObject.Properties)[0].Name) }
        $ErrorActionPreference = 'Continue'
        $out = & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $runner -Path $target 2>&1 |
            ForEach-Object { "$_" }
        $ErrorActionPreference = 'Stop'
        $results[$case.Name] = @{ exit = $LASTEXITCODE; dir = $dir; output = ($out -join "`n") }
    }
} finally {
    for ($i = $created.Count - 1; $i -ge 0; $i--) {
        try { Remove-Item -LiteralPath $created[$i] -Force } catch { }
    }
    try { Remove-Item -LiteralPath $root -Force } catch { }
}
[Console]::OutputEncoding = [Text.Encoding]::UTF8
'T1ACC-JSON-BEGIN'
$results | ConvertTo-Json -Depth 4 -Compress
"""


def _windows_path(path: Path) -> str:
    if os.name == "nt":
        return str(path)
    return subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True, check=True,
                          timeout=30).stdout.strip()


@pytest.fixture(scope="module")
def outcomes() -> dict:
    assert RUNNER.is_file(), RUNNER
    spec = {name: {"files": files, "dir": as_dir} for name, (files, as_dir, _, _) in CASES.items()}
    script = (DRIVER.replace("__RUNNER__", _windows_path(RUNNER).replace("'", "''"))
              .replace("__CASES__", json.dumps(spec).replace("'", "''")))
    assert script.isascii()
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-EncodedCommand", encoded], capture_output=True, timeout=900)
    text = proc.stdout.decode("utf-8", "replace")
    assert proc.returncode == 0 and "T1ACC-JSON-BEGIN" in text, (proc.returncode, text[-3000:],
                                                                  proc.stderr.decode("utf-8", "replace")[-2000:])
    return json.loads(text.split("T1ACC-JSON-BEGIN", 1)[1].strip())


def test_synthetic_containers_actually_reached_pester(outcomes):
    assert set(outcomes) == set(CASES)
    for name, result in outcomes.items():
        assert "Pester 5." in result["output"], (name, result["output"][-2000:])


@pytest.mark.parametrize("name", [n for n, c in CASES.items() if c[2]])
def test_failure_exits_nonzero_and_names_failed_container(name, outcomes):
    result = outcomes[name]
    assert result["exit"] != 0, (name, result["output"][-2500:])
    lines = result["output"].splitlines()
    for file in CASES[name][3]:
        named = [l for l in lines if file in l and "fail" in l.lower()]
        assert named, (name, file, result["output"][-2500:])


def test_passing_container_is_not_named_failed(outcomes):
    lines = outcomes["dir_good_and_broken"]["output"].splitlines()
    assert not [l for l in lines if "Good.Tests.ps1" in l and "fail" in l.lower()], lines[-30:]


@pytest.mark.parametrize("name", [n for n, c in CASES.items() if not c[2]])
def test_all_passing_exits_zero(name, outcomes):
    result = outcomes[name]
    assert result["exit"] == 0, (name, result["output"][-2500:])
