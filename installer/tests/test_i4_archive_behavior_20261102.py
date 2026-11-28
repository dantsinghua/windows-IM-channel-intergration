"""I4 独立行为门：真实归档段/helper + 微型假归档器，绝不执行完整 build。

只启动 powershell.exe 与本测试编译的无产品逻辑假进程。固定手写预期；
定点错误仅在内存脚本副本/隔离夹具中注入，不改产品文件。
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile

import pytest


REPO = Path(__file__).resolve().parents[2]
BUILD = REPO / "installer/build/build.ps1"
HELPER = REPO / "installer/build/QTrade.BuildSpace.psm1"
MEMBERS = ["pkg/first/setup.bin", "pkg/second/setup.bin", "pkg/unicode/测试.bin"]


def winpath(path):
    p = str(Path(path).resolve())
    if os.name == "nt":
        return p
    assert p.startswith("/mnt/") and p[6] == "/", "I4 requires Windows-visible isolated files"
    return p[5].upper() + ":\\" + p[7:].replace("/", "\\")


def powershell(script, *, timeout=45, env=None):
    assert script.isascii(), "Windows inline scripts must remain ASCII"
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, env=env,
    )


# The fake models only native argv/CWD and an archive listing, never installation.
# Both compressed directories contain setup.bin to expose accidental flattening.
FAKE_ARCHIVER = r'''
using System;
using System.IO;
using System.Text;
using System.Linq;
using System.Collections.Generic;
public class I4FakeArchive {
    public static int Main(string[] args) {
        string root = Environment.GetEnvironmentVariable("I4_ROOT");
        string mode = Environment.GetEnvironmentVariable("I4_CASE");
        string stage = Environment.GetEnvironmentVariable("I4_STAGE");
        string phase = args[0] == "l" ? "listing" : (args.Contains("-mx=0") ? "packed" : "solid");
        File.WriteAllLines(Path.Combine(root, phase + ".argv"),
            new [] { Environment.CurrentDirectory }.Concat(args), new UTF8Encoding(false));
        File.WriteAllText(Path.Combine(root, "child.pid"), System.Diagnostics.Process.GetCurrentProcess().Id.ToString());
        if (mode == "timeout") { System.Threading.Thread.Sleep(10000); return 0; }
        string entries = Path.Combine(root, "entries.txt");
        if (phase == "solid") {
            File.WriteAllLines(entries, new [] { "install\\manifest.json", "plain\\readme.txt" }, new UTF8Encoding(false));
            File.WriteAllText(args[7], "fake archive, not an installable artifact");
            return 0;
        }
        if (phase == "packed") {
            foreach (string value in args.Skip(5)) {
                if (File.Exists(value)) {
                    string name = Path.IsPathRooted(value) ? Path.GetFileName(value) : value;
                    File.AppendAllText(entries, name + "\n", new UTF8Encoding(false));
                }
            }
            return 0;
        }
        var names = File.ReadAllLines(entries, Encoding.UTF8).ToList();
        if (mode == "missing-member") names.Remove("pkg\\second\\setup.bin");
        if (mode == "flattened") names = names.Select(Path.GetFileName).ToList();
        if (mode == "same-name-directory") names[names.IndexOf("pkg\\second\\setup.bin")] = "pkg\\first\\setup.bin";
        if (mode == "unicode-corrupt") names[names.IndexOf("pkg\\unicode\\\u6d4b\u8bd5.bin")] = "pkg\\unicode\\??.bin";
        byte[] bytes = new UTF8Encoding(false).GetBytes(String.Join("\n", names.Select(n => "Path = " + n)) + "\n");
        if (mode == "invalid-utf8") {
            for (int i = 0; i < bytes.Length; i++) if (bytes[i] >= 128) { bytes[i] = 255; break; }
        }
        using (var output = Console.OpenStandardOutput()) { output.Write(bytes, 0, bytes.Length); }
        return mode == "listing-nonzero" ? 2 : 0;
    }
}
'''


HARNESS = r'''
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if (Test-Path -LiteralPath 'C:\ProgramData\QTrade') { throw 'PROTECTED_ROOT_PRESENT' }
$settings = Get-Content -LiteralPath '__SETTINGS__' -Raw -Encoding UTF8 | ConvertFrom-Json
$root = $settings.root
$StageDir = $settings.stage
$OutDir = $root
$ArchivePath = Join-Path $root 'payload.7z'
$SevenZip = $settings.fake
$BuildReserveGB = 0
$env:I4_ROOT = $root
$env:I4_STAGE = $StageDir
$env:I4_CASE = $settings.mode
$errors = $null
$tokens = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($settings.build, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) { throw 'BUILD_PARSE_FAILED' }
$helperAst = [Management.Automation.Language.Parser]::ParseFile($settings.helper, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) { throw 'HELPER_PARSE_FAILED' }
Import-Module $settings.helper -Force
function Write-Ok { param($Message) }
function Write-Bad { param($Message) }
$statements = @($ast.EndBlock.Statements)
$first = @($statements | Where-Object {
    $_ -is [Management.Automation.Language.AssignmentStatementAst] -and $_.Left.Extent.Text -eq '$packedEntries'
})
$last = @($statements | Where-Object {
    $_ -is [Management.Automation.Language.IfStatementAst] -and $_.Clauses[0].Item1.Extent.Text -eq '$lost.Count -gt 0'
})
if ($first.Count -ne 1 -or $last.Count -ne 1) { throw 'ARCHIVE_BOUNDARY_AMBIGUOUS' }
$source = [IO.File]::ReadAllText($settings.build)
$block = $source.Substring($first[0].Extent.StartOffset, $last[0].Extent.EndOffset - $first[0].Extent.StartOffset)
if ($settings.mode -eq 'no-cwd') {
    $old = '-WorkingDirectory $StageDir'
    if (-not $block.Contains($old)) { throw 'MUTATION_TARGET_MISSING' }
    $block = $block.Replace($old, '')
}
if ($settings.mode -eq 'absolute-input') {
    $old = '$ArchivePath) + $rel'
    if (-not $block.Contains($old)) { throw 'MUTATION_TARGET_MISSING' }
    $block = $block.Replace($old, '$ArchivePath) + @($rel | ForEach-Object { Join-Path $StageDir $_ })')
}
if ($settings.mode -eq 'no-manifest-check') {
    $old = 'if ($lost.Count -gt 0)'
    if (-not $block.Contains($old)) { throw 'MUTATION_TARGET_MISSING' }
    $block = $block.Replace($old, 'if ($false)')
    $env:I4_CASE = 'missing-member'
}
$beforeEncoding = [Console]::OutputEncoding.CodePage
try {
    if ($settings.mode -eq 'reserve') {
        Invoke-QtBuildNative -FilePath $SevenZip -Arguments @('a') -BudgetPath $OutDir -ReserveBytes ([long]::MaxValue)
    } elseif ($settings.mode -eq 'timeout') {
        Invoke-QtBuildNative -FilePath $SevenZip -Arguments @('a') -BudgetPath $OutDir -ReserveBytes 0 -TimeoutSeconds 1
    } else {
        & ([scriptblock]::Create($block))
    }
    $result = @{ ok = $true; error = '' }
} catch {
    $result = @{ ok = $false; error = $_.Exception.Message }
} finally {
    if (Test-Path -LiteralPath 'C:\ProgramData\QTrade') { throw 'PROTECTED_ROOT_CREATED' }
}
$result.encoding_restored = ([Console]::OutputEncoding.CodePage -eq $beforeEncoding)
$pidFile = Join-Path $root 'child.pid'
$result.child_alive = $false
if (Test-Path -LiteralPath $pidFile) {
    $childId = [int]([IO.File]::ReadAllText($pidFile))
    $result.child_alive = $null -ne (Get-Process -Id $childId -ErrorAction SilentlyContinue)
}
$result | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root 'result.json') -Encoding UTF8
'''


@pytest.fixture(scope="module")
def i4_backend():
    probe = powershell("[Console]::Write([IO.Path]::GetTempPath())")
    assert probe.returncode == 0, probe.stdout.decode(errors="replace")
    win_temp = probe.stdout.decode().strip().replace("\\", "/")
    local_temp = Path(win_temp) if os.name == "nt" else Path("/mnt") / win_temp[0].lower() / win_temp[3:]
    with tempfile.TemporaryDirectory(prefix="qtrade-i4-tests-", dir=local_temp) as folder:
        base = Path(folder)
        cs = base / "I4FakeArchive.cs"
        cs.write_text(FAKE_ARCHIVER, encoding="ascii")
        exe = base / "I4FakeArchive.exe"
        compile_script = (
            "$ErrorActionPreference = 'Stop'; "
            "if (Test-Path -LiteralPath 'C:\\ProgramData\\QTrade') { throw 'PROTECTED_ROOT_PRESENT' }; "
            f"Add-Type -Path '{winpath(cs)}' -OutputAssembly '{winpath(exe)}' -OutputType ConsoleApplication"
        )
        result = powershell(compile_script)
        assert result.returncode == 0, result.stdout.decode(errors="replace")
        assert exe.stat().st_size < 100_000, "Only the tiny test fake is allowed"
        yield base, exe
        post = powershell("if (Test-Path -LiteralPath 'C:\\ProgramData\\QTrade') { exit 2 }")
        assert post.returncode == 0, "Protected production directory appeared"


def run_archive_case(i4_backend, mode="good"):
    # Explicit test-only mutation switch for independently recorded RED runs.
    mode = os.environ.get("QTRADE_I4_NEGATIVE_CONTROL", mode)
    assert mode in {
        "good", "no-cwd", "absolute-input", "flattened", "missing-member",
        "same-name-directory", "unicode-corrupt", "invalid-utf8", "listing-nonzero",
        "no-manifest-check", "reserve", "timeout",
    }
    base, exe = i4_backend
    root = Path(tempfile.mkdtemp(prefix=mode + "-", dir=base))
    stage = root / "stage 测试"
    for name in ["plain/readme.txt", *MEMBERS]:
        file = stage / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"isolated test fixture\n")
    install = stage / "install"
    install.mkdir()
    (install / ".packed-entries.txt").write_text("\n".join(MEMBERS) + "\n", encoding="utf-8-sig")
    (install / "manifest.json").write_text(json.dumps({"files": [
        {"path": name} for name in ["plain/readme.txt", *MEMBERS]
    ]}, ensure_ascii=False), encoding="utf-8-sig")
    settings = root / "settings.json"
    settings.write_text(json.dumps({
        "root": winpath(root), "stage": winpath(stage), "fake": winpath(exe),
        "build": winpath(BUILD), "helper": winpath(HELPER), "mode": mode,
    }, ensure_ascii=True), encoding="ascii")
    script = HARNESS.replace("__SETTINGS__", winpath(settings))
    script_path = root / "harness.ps1"
    script_path.write_bytes(b"\xef\xbb\xbf" + script.replace("\n", "\r\n").encode("ascii"))
    result = powershell(script)
    assert result.returncode == 0, result.stdout.decode(errors="replace")
    observed = json.loads((root / "result.json").read_text(encoding="utf-8-sig"))
    observed["root"] = root
    observed["stage"] = stage
    assert observed["encoding_restored"], "Listing must restore caller output encoding"
    return observed


def assert_archive_contract(observed):
    assert observed["ok"], "Real archive block rejected fixture: " + observed["error"]
    root, stage = observed["root"], observed["stage"]
    solid = (root / "solid.argv").read_text(encoding="utf-8").splitlines()
    packed = (root / "packed.argv").read_text(encoding="utf-8").splitlines()
    listing = (root / "listing.argv").read_text(encoding="utf-8").splitlines()
    assert solid[1:] == [
        "a", "-t7z", "-mx=9", "-m0=lzma2", "-ms=on", "-mf=BCJ2", "-mmt=2",
        winpath(root / "payload.7z"), winpath(stage) + "\\*",
        "-x!pkg\\first\\setup.bin", "-x!pkg\\second\\setup.bin", "-x!pkg\\unicode\\测试.bin",
        "-x!install\\.packed-entries.txt",
    ]
    assert packed[0].casefold() == winpath(stage).casefold(), "Packed child CWD must be stage"
    assert packed[1:] == [
        "a", "-t7z", "-mx=0", "-ms=off", winpath(root / "payload.7z"),
        "pkg\\first\\setup.bin", "pkg\\second\\setup.bin", "pkg\\unicode\\测试.bin",
    ], "Packed inputs must retain relative directory names"
    assert listing[1:] == ["l", "-ba", "-slt", "-sccUTF-8", winpath(root / "payload.7z")]


def test_real_archive_block_uses_two_blocks_relative_inputs_and_utf8_listing(i4_backend):
    assert_archive_contract(run_archive_case(i4_backend))


@pytest.mark.parametrize("mode", [
    "no-cwd", "absolute-input", "flattened", "missing-member", "same-name-directory",
    "unicode-corrupt", "invalid-utf8", "listing-nonzero",
])
def test_real_archive_block_rejects_wrong_paths_or_listing(i4_backend, mode):
    observed = run_archive_case(i4_backend, mode)
    assert not observed["ok"], f"Archive defect {mode} must fail closed"
    if mode == "listing-nonzero":
        assert "Archive listing failed with exit code 2" in observed["error"]
    else:
        assert "manifest" in observed["error"], "Must fail on missing archive members, not harness setup"
    # The exact same successful-archive gate must turn RED for each bad copy.
    with pytest.raises(AssertionError, match="Real archive block rejected fixture"):
        assert_archive_contract(observed)


def test_real_helper_reserve_rejects_before_creating_native_child(i4_backend):
    observed = run_archive_case(i4_backend, "reserve")
    assert not observed["ok"] and "BUILD_DISK_BUDGET_EXCEEDED" in observed["error"]
    assert not (observed["root"] / "child.pid").exists()


def test_real_helper_timeout_reaps_its_owned_child(i4_backend):
    observed = run_archive_case(i4_backend, "timeout")
    assert not observed["ok"] and "BUILD_CHILD_TIMEOUT" in observed["error"]
    assert (observed["root"] / "child.pid").exists()
    assert not observed["child_alive"], "Timed-out test child must have exited"
