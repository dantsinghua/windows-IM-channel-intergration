import codecs
import os
import shutil
import subprocess
from pathlib import Path

import pytest


INSTALLER = Path(__file__).resolve().parents[1]
ASCII = b"# ascii\r\n"
HIGH = b"# " + "\u4e2d\u6587".encode() + b"\r\n"
LEGACY = [
    "engine/MoDuLeS/qTrAdE.WsL.PsM1",
    "build/PoRtAbLe-PaYlOaD.Ps1",
    "signing/qTrAdE.sIgNiNg.PsM1",
    "tests/qTrAdE.bUiLd.EnCoDiNg.TeStS.Ps1",
]


@pytest.mark.skipif(os.name != "nt", reason="Requires Windows PowerShell 5.1")
@pytest.mark.parametrize(
    ("relative", "data", "accepted"),
    [
        *((path, codecs.BOM_UTF8 + HIGH, True) for path in LEGACY),
        *((path, ASCII, False) for path in LEGACY),
        *((group + "/new ASCII.Ps1", ASCII, True) for group in ("build", "engine", "signing", "tests")),
        ("engine/modules/empty.PsM1", b"", True),
        ("engine/modules/new-bom.ps1", codecs.BOM_UTF8 + ASCII, False),
        ("engine/modules/new-unicode.psm1", HIGH, False),
        ("engine/modules/new-binary.ps1", ASCII + b"\x80", False),
        ("signing/nested/portable-payload.ps1", codecs.BOM_UTF8 + ASCII, False),
    ],
    ids=[
        "legacy-engine-bom", "legacy-build-bom", "legacy-signing-bom", "legacy-tests-bom",
        "legacy-engine-ascii", "legacy-build-ascii", "legacy-signing-ascii", "legacy-tests-ascii",
        "new-build-ascii", "new-engine-ascii", "new-signing-ascii", "new-tests-ascii",
        "new-empty", "new-bom", "new-unicode", "new-high-byte", "same-basename-new-directory",
    ],
)
def test_w1_real_checkonly(tmp_path, relative, data, accepted):
    installer = tmp_path / "MiXeD Case Installer"
    for name in ("build", "engine", "signing", "tests", "FakeData", "Temp"):
        (installer / name).mkdir(parents=True)
    build = installer / "build"
    for file in (INSTALLER / "build").iterdir():
        if file.is_file() and file.suffix.lower() in (".ps1", ".psm1", ".json"):
            shutil.copyfile(file, build / file.name)
    target = installer / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)

    # Reaching G1b proves that G1 accepted the script. A malformed synthetic
    # CMD stops CheckOnly there, before any executable or packaging action.
    stop = installer / "engine" / "w1-stop-at-g1b.cmd"
    stop.write_bytes(b"rem stop here\n")
    inert_tool = installer / "inert-tool.txt"
    inert_tool.write_bytes(b"")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    env = dict(os.environ, ProgramData=str(installer / "FakeData"), TEMP=str(installer / "Temp"), TMP=str(installer / "Temp"))
    result = subprocess.run(
        [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(build / "build.ps1"),
         "-CheckOnly", "-IsccPath", str(inert_tool), "-SevenZipPath", str(inert_tool),
         "-SfxStubPath", str(inert_tool)],
        env=env, cwd=installer.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45,
    )
    out = result.stdout.lower()
    assert result.returncode != 0 and b"== g1 " in out
    assert (b"== g1b " in out) == accepted
    assert b"[fail]" in out and (stop.name.lower().encode() if accepted else target.name.lower().encode()) in out
