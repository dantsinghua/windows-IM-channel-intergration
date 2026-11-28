"""Source-level guards for assets needed before Inno copies [Files] to {app}."""
import re
from fnmatch import fnmatchcase
from pathlib import Path

from engine_sources import read_engine_source

ENGINE = Path(__file__).resolve().parents[1] / "engine"
ISS = ENGINE / "qtrade-setup-engine.iss"


def _procedure(text, name):
    start = re.search(rf"^(?:procedure|function) {name}\(", text, re.M)
    assert start, name
    body = re.split(r"^(?:procedure|function) ", text[start.end():], maxsplit=1, flags=re.M)[0]
    return re.sub(r"(?m)^\s*//[^\n]*", "", body)


def test_dispatcher_available_before_first_step():
    text = read_engine_source(ISS, encoding="utf-8-sig")
    run = _procedure(text, "RunStep")
    prepare = _procedure(text, "EnsureEngineScripts")
    assert run.index("  EnsureEngineScripts();") < run.index("{tmp}\\qte\\run-step.ps1")
    assert re.search(
        r"(?m)^\s*ExtractTemporaryFile\('run-step[.]ps1'\);\s*"
        r"if not FileCopy\(Tmp \+ '\\run-step[.]ps1', Qte \+ '\\run-step[.]ps1', False\) then",
        prepare,
    )
    assert re.search(r'(?mi)^Source:\s*"run-step[.]ps1";\s*Flags:\s*dontcopy\b', text)


def test_temporary_masks_cover_files_installed_in_engine_modules():
    text = read_engine_source(ISS, encoding="utf-8-sig")
    files = re.search(r"(?mis)^\[Files\]\s*$(.*?)^\[", text)[1]
    assets, temporary = set(), set()
    for name, flags in re.findall(r'(?mi)^Source:\s*"modules\\([^"]+)";\s*(.+)$', files):
        found = {p.name for p in (ENGINE / "modules").glob(name)}
        assert found, name
        if re.search(r"(?i)\bFlags:\s*[^;]*\bdontcopy\b", flags):
            temporary.update(found)
        elif re.search(r'(?i)DestDir:\s*"\{app\}\\install\\engine\\modules"', flags):
            assets.update(found)
    assert assets and assets <= temporary
    body = _procedure(text, "EnsureEngineScripts")
    masks = re.findall(r"(?m)^\s*ExtractTemporaryFiles\('([^']+)'\);", body)
    if re.search(r"(?m)^\s*ExtractTemporaryFiles\(Mask\);", body):
        loop = re.search(r"for Part := (\d+) to (\d+) do\s+begin\s+case Part of\s+(.*?)end;\s*ExtractTemporaryFiles\(Mask\);", body, re.S)
        assert loop
        cases = dict(re.findall(r"(?m)^\s*(\d+): Mask := '([^']+)';\s*$", loop[3]))
        masks.extend(cases[str(i)] for i in range(int(loop[1]), int(loop[2]) + 1))
    assert assets <= {name for name in temporary if any(fnmatchcase(name, pat) for pat in masks)}
    assert re.search(r"if FileCopy\(Tmp \+ '\\' \+ FindRec.Name, ModDir \+ '\\' \+ FindRec.Name, False\) then", body)
