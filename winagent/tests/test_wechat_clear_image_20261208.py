"""微信清晰原图与高清图分级读取、缩略图拦截、写盘竞态与账号库活跃定位正反例回归。"""
from __future__ import annotations

import base64
import io
import json
import os
import time
from pathlib import Path
from urllib.parse import unquote

import pytest
from PIL import Image

from qtrade_winagent.errors import NOT_READY, WaError
from qtrade_winagent.win import wechat as native
from tests.conftest import attach_user_agent, build_rig, client

MD5 = "ab" * 16
STEM = "msg\\attach\\" + "cd" * 16 + "\\2026-12\\Img\\" + "ef" * 16


def _make_image_bytes(fmt: str = "PNG", size: tuple[int, int] = (16, 12), color: tuple[int, int, int] = (20, 80, 160)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    img.save(buf, format=fmt)
    return buf.getvalue()


PNG_HD = _make_image_bytes("PNG", (32, 24), (10, 120, 40))
JPEG_ORIG = _make_image_bytes("JPEG", (64, 48), (180, 40, 20))
WEBP_ORIG = _make_image_bytes("WEBP", (24, 24), (40, 40, 180))


def _handle(uid: str = "wxid_synthetic", path: str = STEM) -> str:
    raw = json.dumps({"uid": uid, "md5": MD5, "path": path}, separators=(",", ":")).encode("utf-8")
    return "wximage-v1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _setup_media_backend(tmp_path: Path, monkeypatch, responder):
    account = tmp_path / "wxid_synthetic"
    account.mkdir()
    backend = native.WinWeChat(chatlog_port=5030)
    identity = ("wxid_synthetic", 101, 200.0, 102, 201.0, str(account))
    backend._server_account = (identity[0], str(account))
    monkeypatch.setattr(backend, "_send_identity", lambda: identity)
    monkeypatch.setattr(backend, "current_wxid", lambda: identity[0])
    monkeypatch.setattr(backend, "_account_dir", lambda: str(account))
    calls: list[str] = []

    class _Resp(io.BytesIO):
        status = 200
        headers = {"Content-Type": "application/octet-stream"}

    def fake_open(url: str, **kwargs):
        calls.append(url)
        return _Resp(responder(url))

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    return backend, account, calls


def _disk_path(account: Path, rel_win: str) -> Path:
    target = account.joinpath(*rel_win.split("\\"))
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


async def test_thumbnail_only_on_disk_is_rejected_as_retryable_without_calling_chatlog(tmp_path, monkeypatch):
    """反例:磁盘仅落盘 _t.dat 缩略图时,绝不调 chatlog 解缩略图冒充原图,必须返回可重试 thumbnail_only。"""
    backend, account, calls = _setup_media_backend(tmp_path, monkeypatch, lambda _: PNG_HD)
    _disk_path(account, STEM + "_t.dat").write_bytes(b"encrypted-thumb-bytes")

    with pytest.raises(WaError) as exc_info:
        await backend.media_resource(_handle())
    err = exc_info.value
    assert err.code == NOT_READY
    assert err.reason == "wechat_media_thumbnail_only"
    assert err.retryable is True
    assert calls == [], "仅缩略图在盘时不应请求 chatlog 把模糊缩略图拉回"


async def test_explicit_t_dat_suffix_upgrades_to_hd_and_then_original_as_files_arrive(tmp_path, monkeypatch):
    """正例时序:即使 chatlog contents.path 带 _t.dat 后缀,仍按磁盘实际 _t.dat -> _h.dat -> .dat 逐级升级且剥除 _t.dat 请求。"""
    current_payload = {"body": PNG_HD}
    backend, account, calls = _setup_media_backend(tmp_path, monkeypatch, lambda _: current_payload["body"])
    thumb = _disk_path(account, STEM + "_t.dat")
    thumb.write_bytes(b"encrypted-thumb")

    # 阶段 1: 仅有 _t.dat -> 可重试等待
    with pytest.raises(WaError) as e1:
        await backend.media_resource(_handle(path=STEM + "_t.dat"))
    assert e1.value.reason == "wechat_media_thumbnail_only" and e1.value.retryable is True

    # 阶段 2: _h.dat 自动下载落盘 -> 返回 hd 等级,且请求 URL 已剥掉 _t.dat 防止锁在缩略图
    hd = _disk_path(account, STEM + "_h.dat")
    hd.write_bytes(b"encrypted-hd-payload")
    raw_hd, quality_hd = await backend.media_resource(_handle(path=STEM + "_t.dat"))
    assert raw_hd == PNG_HD and quality_hd == "hd"
    assert not unquote(calls[-1]).lower().endswith("_t.dat")
    assert unquote(calls[-1]).endswith("," + STEM)

    # 阶段 3: .dat 原图落盘 -> 优先升级为 original
    orig = _disk_path(account, STEM + ".dat")
    orig.write_bytes(b"encrypted-original-payload")
    current_payload["body"] = JPEG_ORIG
    raw_orig, quality_orig = await backend.media_resource(_handle(path=STEM + "_t.dat"))
    assert raw_orig == JPEG_ORIG and quality_orig == "original"
    assert await backend.media(_handle()) == JPEG_ORIG


@pytest.mark.parametrize("zero_suffix", [".dat", "_h.dat"])
async def test_zero_byte_placeholder_is_classified_as_retryable_write_incomplete(tmp_path, monkeypatch, zero_suffix):
    """反例:微信刚创建 0 字节 .dat / _h.dat 占位文件尚未刷盘时,报可重试 write_incomplete 而非误退回 _t.dat。"""
    backend, account, calls = _setup_media_backend(tmp_path, monkeypatch, lambda _: JPEG_ORIG)
    _disk_path(account, STEM + "_t.dat").write_bytes(b"encrypted-thumb")
    _disk_path(account, STEM + zero_suffix).write_bytes(b"")

    with pytest.raises(WaError) as exc_info:
        await backend.media_resource(_handle())
    assert exc_info.value.reason == "wechat_media_write_incomplete"
    assert exc_info.value.retryable is True
    assert calls == []


async def test_partial_flush_decode_failure_is_retryable_when_fresh_but_permanent_when_stale(tmp_path, monkeypatch):
    """正反例对照:刚写入(mtime 15s 内)的半截文件解码失败判可重试 write_incomplete;陈旧静态坏文件判永久 invalid_image。"""
    backend, account, _ = _setup_media_backend(tmp_path, monkeypatch, lambda _: JPEG_ORIG[:12])
    orig = _disk_path(account, STEM + ".dat")
    orig.write_bytes(b"flushing-partial-v2-dat")
    now = time.time()
    os.utime(orig, (now, now))

    with pytest.raises(WaError) as fresh_err:
        await backend.media_resource(_handle())
    assert fresh_err.value.reason == "wechat_media_write_incomplete"
    assert fresh_err.value.retryable is True

    stale = now - 120.0
    os.utime(orig, (stale, stale))
    with pytest.raises(WaError) as stale_err:
        await backend.media_resource(_handle())
    assert stale_err.value.reason == "wechat_media_invalid_image"
    assert stale_err.value.retryable is False


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlink unsupported")
async def test_symlink_dat_escaping_account_root_is_rejected(tmp_path, monkeypatch):
    """反例:账号目录内若出现指向外部文件的 .dat 软链,必须在发起 HTTP 前直接拒绝。"""
    backend, account, calls = _setup_media_backend(tmp_path, monkeypatch, lambda _: PNG_HD)
    outside = tmp_path / "outside-secret.dat"
    outside.write_bytes(b"secret")
    link = _disk_path(account, STEM + ".dat")
    link.symlink_to(outside)

    with pytest.raises(ValueError, match="escapes"):
        await backend.media_resource(_handle())
    assert calls == []


def test_current_wxid_prefers_active_db_wal_over_touched_historical_directory(tmp_path, monkeypatch):
    """正反例:历史 wxid 顶层目录被资源管理器或杀软触碰 mtime 后,current_wxid 仍锁定真实写库的在线账号。"""
    data_dir = tmp_path / "xwechat_files"
    live_db = data_dir / "wxid_live_quote" / "db_storage" / "message_0.db-wal"
    old_db = data_dir / "wxid_historical" / "db_storage" / "message_0.db"
    live_db.parent.mkdir(parents=True)
    old_db.parent.mkdir(parents=True)
    live_db.write_bytes(b"active-wal")
    old_db.write_bytes(b"stale-db")

    t0 = time.time() - 3600
    os.utime(old_db, (t0, t0))
    os.utime(live_db, (t0 + 600, t0 + 600))
    os.utime(data_dir / "wxid_live_quote", (t0 + 600, t0 + 600))
    # 模拟资源管理器/杀软刚触碰了历史账号顶层目录(目录 mtime 比在线账号晚 3000 秒)
    os.utime(data_dir / "wxid_historical", (t0 + 3600, t0 + 3600))

    backend = native.WinWeChat()
    monkeypatch.setattr(backend, "locate", lambda: {"data_dir": str(data_dir)})
    assert backend.current_wxid() == "wxid_live_quote"


async def test_http_route_propagates_quality_header_mime_and_retryable_thumbnail_error(tmp_path):
    """端到端管道契约:/wa/v1/wechat/media/{key} 正确返回魔数 Content-Type、X-WeChat-Image-Quality 头与 retryable 错误体。"""
    rig = build_rig(tmp_path)
    state = {"mode": "thumb"}

    async def fake_media_resource(key: str) -> tuple[bytes, str]:
        if state["mode"] == "thumb":
            raise WaError(NOT_READY, "thumbnail only", reason="wechat_media_thumbnail_only", retryable=True)
        if state["mode"] == "hd":
            return PNG_HD, "hd"
        return WEBP_ORIG, "original"

    rig.wechat.media_resource = fake_media_resource  # type: ignore[attr-defined]
    ua = await attach_user_agent(rig)
    try:
        async with client(rig) as c:
            r1 = await c.get("/wa/v1/wechat/media/synthetic_key")
            assert r1.status_code == 503
            err = r1.json()["error"]
            assert err["reason"] == "wechat_media_thumbnail_only" and err["retryable"] is True

            state["mode"] = "hd"
            r2 = await c.get("/wa/v1/wechat/media/synthetic_key")
            assert r2.status_code == 200
            assert r2.headers["content-type"] == "image/png"
            assert r2.headers["x-wechat-image-quality"] == "hd"
            assert r2.content == PNG_HD

            state["mode"] = "original"
            r3 = await c.get("/wa/v1/wechat/media/synthetic_key")
            assert r3.status_code == 200
            assert r3.headers["content-type"] == "image/webp"
            assert r3.headers["x-wechat-image-quality"] == "original"
            assert r3.content == WEBP_ORIG
    finally:
        await ua.stop()
        await rig.deps.hub.stop()
        rig.db.close()
