"""P-02: real spawn pipeline, synthetic process; no Chatlog/account execution."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qtrade_winagent.win import wechat as native


@pytest.fixture
def spawn_rig(tmp_path, monkeypatch):
    assets = tmp_path / "trusted tools 空格"
    assets.mkdir()
    work = tmp_path / "independent work"
    work.mkdir()
    (assets / "chatlog.exe").write_bytes(b"synthetic not executable")
    # No system tool lookup or decoding is implied by a synthetic asset.
    (assets / "ffmpeg.exe").write_bytes(b"synthetic dependency")
    (work / "ffmpeg.exe").write_bytes(b"cwd decoy")
    backend = native.WinWeChat(chatlog_dir=str(assets), chatlog_work_dir=str(work),
                              temp_dir=str(tmp_path / "temp"))
    monkeypatch.setattr(backend, "_process_created", lambda pid: 100.0)
    monkeypatch.setattr(backend, "_record_process", lambda *args: None)
    stream = SimpleNamespace(readline=AsyncMock(return_value=b""))
    process = SimpleNamespace(pid=8123, returncode=None, stdout=stream)
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return backend, assets, work, spawn


@pytest.mark.parametrize("inherited", [None, "wrong-relative-ffmpeg", "C:\\untrusted\\ffmpeg.exe"])
async def test_server_pins_bundled_absolute_ffmpeg_without_changing_parent_or_other_env(spawn_rig, monkeypatch, inherited):
    backend, assets, work, spawn = spawn_rig
    monkeypatch.setenv("PATH", "synthetic-parent-path")
    for name in ("TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, "synthetic-" + name)
    if inherited is None:
        monkeypatch.delenv("FFMPEG_PATH", raising=False)
    else:
        monkeypatch.setenv("FFMPEG_PATH", inherited)
    parent = dict(os.environ)
    await backend._spawn_owned([str(assets / "chatlog.exe"), "server"], str(work / "server.log"))
    await asyncio.gather(*list(native._PUMPS))
    child = spawn.call_args.kwargs.get("env")
    assert isinstance(child, dict), "server process must receive an explicit environment snapshot"
    assert child["FFMPEG_PATH"] == os.path.abspath(str(assets / "ffmpeg.exe"))
    assert {k: v for k, v in child.items() if k != "FFMPEG_PATH"} == {
        k: v for k, v in parent.items() if k != "FFMPEG_PATH"}
    assert dict(os.environ) == parent
    assert spawn.call_args.kwargs["cwd"] == str(work)


@pytest.mark.parametrize("asset_state", ["missing", "corrupt"])
async def test_missing_or_corrupt_bundled_tool_cannot_fall_back_to_cwd_decoy(spawn_rig, monkeypatch, asset_state):
    backend, assets, work, spawn = spawn_rig
    if asset_state == "missing":
        (assets / "ffmpeg.exe").unlink()
    else:
        (assets / "ffmpeg.exe").write_bytes(b"not a PE")
    # Either fail explicitly before spawn, or pass the exact bundled path so
    # Chatlog reports the dependency failure. Searching a decoy is never valid.
    try:
        await backend._spawn_owned([str(assets / "chatlog.exe"), "server"], str(work / "server.log"))
    except native.WaError as exc:
        assert "ffmpeg" in str(exc).lower() or "ffmpeg" in str(exc.reason).lower()
        spawn.assert_not_awaited()
        return
    await asyncio.gather(*list(native._PUMPS))
    child = spawn.call_args.kwargs.get("env", {})
    assert child.get("FFMPEG_PATH") == os.path.abspath(str(assets / "ffmpeg.exe"))


async def test_key_mode_does_not_require_ffmpeg_or_change_environment(spawn_rig, monkeypatch):
    backend, assets, work, spawn = spawn_rig
    (assets / "ffmpeg.exe").unlink()
    monkeypatch.setenv("FFMPEG_PATH", "synthetic-existing-setting")
    parent = dict(os.environ)
    await backend._spawn_owned([str(assets / "chatlog.exe"), "key"], str(work / "key.log"))
    await asyncio.gather(*list(native._PUMPS))
    child = spawn.call_args.kwargs.get("env")
    assert child is None or child == parent
    assert dict(os.environ) == parent
