"""媒体子系统(02 §2.8.2 媒体策略;#96 懒加载触发;#50/#55 取用;E-10 保留期由 ``maintenance`` 清)。

- **落盘路径**:``<media_dir>/<yyyymm>/<sha256>``(**无扩展名**,类型记在 ``media.mime``);
  下载中间文件先落 ``<media_dir>/tmp/``(C-09),``fsync`` 后 ``rename`` 进月份目录 —— 半截文件永远不会被当成 ready。
- **mime 按字节头识别,不信 ``Content-Type``**(ibquote 教训,§2.8.2 原句)。
- **去重按 ``sha256``**:同一张图被多账号收到只存一份,``ref_count`` 计数;保留期清理只删 ``ref_count=0`` 的(P-17)。
- **上限按 kind(C-23)**:``image/voice`` 20 MB、``file/video`` 50 MB;超限 ``status='skipped_oversize'`` **不重试**。
- **下载器可注入**(``Downloader`` 协议):开发容器里一律注 ``FakeDownloader``,**绝不出网**;
  真实现 ``UrllibDownloader`` 走标准库 + ``asyncio.to_thread``(§2.3.1 ⑤ 阻塞 I/O 离开事件循环)。
- 磁盘 ``high`` 水位起停下载(``maintenance.media_downloads_allowed``),``critical`` 起连元数据都不写。
"""
from __future__ import annotations
import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional, Protocol

from .events import TZ_SHANGHAI
from .media_files import MediaFiles, _attachment_list

log = logging.getLogger("qtrade.media")

KINDS = ("image", "voice", "file", "video", "other")
#: C-23 上限:``image``/``voice`` 20 MB,``file``/``video`` 50 MB(§2.8.2;与 ChatlogClient.MAX_IMAGE_BYTES 同源)
MAX_BYTES = {kind: (50 if kind in ("file", "video") else 20) * 1024 ** 2 for kind in KINDS}
#: 字节头 → mime(§2.8.2「按字节头识别不信 Content-Type」);认不出的一律 ``application/octet-stream``
MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),                    # RIFF....WEBP;进一步区分见 sniff_mime
    (b"BM", "image/bmp"),
    (b"%PDF-", "application/pdf"),
    (b"PK\x03\x04", "application/zip"),
    (b"\x1f\x8b", "application/gzip"),
    (b"ID3", "audio/mpeg"), (b"\xff\xfb", "audio/mpeg"),
    (b"OggS", "audio/ogg"),
    (b"#!AMR", "audio/amr"),
    (b"\x00\x00\x00\x18ftyp", "video/mp4"), (b"\x00\x00\x00\x20ftyp", "video/mp4"),
)


def sniff_mime(head: bytes) -> str:
    """只看字节头。``RIFF….WEBP`` / ``RIFF….WAVE`` 两个容器要再看第 8~12 字节才分得开。"""
    if head[:4] == b"RIFF" and len(head) >= 12:
        tag = head[8:12]
        for signature, mime in ((b"WEBP", "image/webp"), (b"WAVE", "audio/wav"), (b"AVI ", "video/x-msvideo")):
            if tag == signature:
                return mime
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "video/mp4"
    return next((mime for magic, mime in MAGIC if head.startswith(magic)), "application/octet-stream")


@dataclass
class Fetched:
    """一次下载的结果;``ok=False`` 时 ``reason`` 是落 ``media.fail_reason`` 的那一句。"""
    ok: bool
    data: bytes = b""
    reason: str = ""
    declared_size: Optional[int] = None
    retryable: bool = False
    quality: Optional[str] = None


def _fetched_bytes(data: bytes, max_bytes: int, *, quality: Optional[str] = None) -> Fetched:
    if len(data) > max_bytes:
        return Fetched(False, reason="oversize", declared_size=len(data))
    valid_quality = quality if quality in ("original", "hd", "thumb") else None
    return Fetched(True, data=data, declared_size=len(data), quality=valid_quality)


class MediaFetchError(RuntimeError):
    """A fixed download reason and an explicit transient/permanent decision."""
    def __init__(self, reason: str, *, retryable: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


def winagent_media_error(status: int, raw: bytes) -> MediaFetchError:
    try:
        envelope = json.loads(raw) if isinstance(raw, bytes) and len(raw) <= 4096 else None
    except (ValueError, UnicodeError):
        envelope = None
    error = envelope.get("error") if isinstance(envelope, dict) else None
    error = error if isinstance(error, dict) else {}
    reason = error.get("reason") or error.get("code")
    if not isinstance(reason, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", reason):
        reason = f"winagent_media_http_{status}"
    normalized = reason.lower()
    permanent = ("invalid_image", "identity", "account_mismatch", "invalid_ref", "path_escape", "key_invalid")
    retryable = not any(word in normalized for word in permanent) and (
        normalized == "wechat_media_not_found" or error.get("retryable") is True or status in (408, 429) or 500 <= status <= 599)
    return MediaFetchError(reason, retryable=retryable)



class Downloader(Protocol):
    async def fetch(self, ref: dict[str, Any], *, max_bytes: int) -> Fetched: ...


@dataclass
class FakeDownloader:
    """测试用:``blobs[ref_key] = bytes`` 命中即成功;``fail`` 里的键一律失败。**不出网。**"""
    blobs: dict[str, bytes] = field(default_factory=dict)
    qualities: dict[str, str] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def fetch(self, ref: dict[str, Any], *, max_bytes: int) -> Fetched:
        self.calls.append(dict(ref))
        key = ref_key(ref)
        if key in self.fail:
            return Fetched(False, reason="fake_download_failed")
        blob = self.blobs.get(key)
        if blob is None:
            return Fetched(False, reason="not_found")
        return _fetched_bytes(blob, max_bytes, quality=self.qualities.get(key))


class UrllibDownloader:
    """真下载器(标准库;跑在 ``asyncio.to_thread`` 里)。``honor_env_proxy=False`` 时显式装空 ``ProxyHandler``。

    只认 ``ref.url``(QQ 的 URL 段)与 ``ref.wa_path``(微信 chatlog ``/wa/v1/wechat/media/<md5>``,经 WinAgent 客户端取);
    企点的 ``download_image`` 走 adb 拉文件,由适配器自己给 ``bytes``,不经这里。
    """

    def __init__(self, *, honor_env_proxy: bool = False, wa_raw: Optional[Callable[[str], Any]] = None,
                 wa_media: Optional[Callable[[str], Any]] = None,
                 timeout_s: float = 30.0, user_agent: str = "qtrade-agent"):
        handlers = [] if honor_env_proxy else [urllib.request.ProxyHandler({})]
        self._opener = urllib.request.build_opener(*handlers)
        self._wa_raw = wa_raw
        self._wa_media = wa_media
        self._timeout_s = timeout_s
        self._ua = user_agent

    async def fetch(self, ref: dict[str, Any], *, max_bytes: int) -> Fetched:
        import asyncio
        wa_path = ref.get("wa_path") or ref.get("ref")
        if wa_path:
            prefix = "/wa/v1/wechat/media/"
            if not isinstance(wa_path, str) or not wa_path.startswith(prefix):
                return Fetched(False, reason="invalid_winagent_ref")
            encoded_key = wa_path[len(prefix):]
            key = urllib.parse.unquote(encoded_key)
            if (not encoded_key or len(encoded_key) > 4096
                    or any(ch in encoded_key for ch in "/\\?#")
                    or any(ord(ch) < 32 or ch in "/%?#:" for ch in key)
                    or any(part in ("", ".", "..") for part in key.split("\\"))):
                return Fetched(False, reason="invalid_winagent_ref")
            loader = self._wa_media or self._wa_raw
            if loader is None:
                return Fetched(False, reason="winagent_not_wired")
            try:
                res = await loader(wa_path)
            except MediaFetchError as error:
                return Fetched(False, reason=error.reason, retryable=error.retryable)
            except Exception as e:                       # 会话代理不在线 / chatlog 挂
                transient = isinstance(e, (OSError, TimeoutError)) or getattr(e, "reason", None) == "unreachable"
                return Fetched(False, reason="winagent:" + type(e).__name__, retryable=transient)
            data, quality = res if isinstance(res, tuple) else (res, None)
            return _fetched_bytes(data, max_bytes, quality=quality)
        url = ref.get("url")
        if not url:
            return Fetched(False, reason="no_ref")
        return await asyncio.to_thread(self._get, str(url), max_bytes)

    def _get(self, url: str, max_bytes: int) -> Fetched:
        req = urllib.request.Request(url, headers={"User-Agent": self._ua})
        try:
            with self._opener.open(req, timeout=self._timeout_s) as resp:      # noqa: S310
                declared = int(resp.headers.get("Content-Length") or 0) or None
                if declared and declared > max_bytes:
                    return Fetched(False, reason="oversize", declared_size=declared)
                data = resp.read(max_bytes + 1)          # 多读一个字节:没有 Content-Length 时也能判超限
        except urllib.error.HTTPError as error:
            return Fetched(False, reason=f"http_{error.code}",
                           retryable=error.code in (408, 429) or 500 <= error.code <= 599)
        except (urllib.error.URLError, OSError) as error:
            return Fetched(False, reason="network:" + type(error).__name__, retryable=True)
        except ValueError:
            return Fetched(False, reason="invalid_download_response")
        return _fetched_bytes(data, max_bytes)


def ref_key(ref: dict[str, Any]) -> str:
    """来源引用的稳定键(用于假下载器与「同一引用不重复下载」)。"""
    return str(ref.get("url") or ref.get("wa_path") or ref.get("file") or ref.get("ref") or "")


def kind_of(raw: Optional[str]) -> str:
    return raw if raw in KINDS else "other"


class MediaStore(MediaFiles):
    """``media`` 表 + 落盘的唯一入口(02 §2.8.2)。

    ``disk_allows()`` 由装配方接 ``maintenance.media_downloads_allowed``(high 水位起转 lazy);
    ``ingest_allows()`` 接 ``maintenance.ingest_allowed``(critical 起连元数据都不写)。
    """
    MAX_AUTO_ATTEMPTS = 5
    RETRY_BASE_MS = 30000
    RETRY_MAX_MS = 300000
    DOWNLOAD_LEASE_MS = 120000

    def __init__(self, store, *, media_dir: str, downloader: Optional[Downloader] = None,
                 clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 disk_allows: Optional[Callable[[], bool]] = None,
                 ingest_allows: Optional[Callable[[], bool]] = None,
                 write_guard: Optional[Callable[[str], Any]] = None):
        self._store = store
        self.media_dir = media_dir
        self._dl = downloader
        self._clock = clock
        self._disk_allows = disk_allows or (lambda: True)
        self._ingest_allows = ingest_allows or (lambda: True)
        #: §2.8.8「`store`/`mail`/`media` 任何写失败第一诊断项是磁盘满」——**落盘这一路此前没有包**:
        #: `open/write/fsync` 的 `ENOSPC` 会原样冒上去,被各处 `except Exception` 兜成 `INTERNAL` + 可重试。
        #: 装配方(`app.py`)挂 `maintenance.guard_write`;缺省空壳 ⇒ 未装配 maintenance 时行为逐字不变。
        self.write_guard: Callable[[str], Any] = write_guard or (lambda what: nullcontext())

    # ------------------------------------------------------------------ 从 messages.media_json 建行(eager/lazy 策略的落点)
    #: 02 §7.1 ``[media] policy``:per-kind 的 ``eager|lazy``(账号/会话级 ``media_policy_json`` 可覆盖;本期只用全局)
    DEFAULT_POLICY = {"image": "eager", "voice": "eager", "file": "lazy", "video": "lazy", "other": "lazy"}

    def scan_messages(self, *, limit: int = 200, now_ms: Optional[int] = None) -> list[int]:
        """把还没有 ``media_id`` 的 ``messages.media_json`` 条目建成 ``media`` 行,并把 ``media_id``/``state`` 写回该数组。

        适配器入库时只记引用(``{kind, file/url, state:'pending'}``),**下载与落盘归本模块**(§2.8.2);
        这里是两者之间的唯一桥。返回本轮新建的 ``media.id`` 列表。
        """
        now = now_ms or self._clock()
        rows = self._store.con.execute(
            "SELECT id FROM messages m WHERE media_json IS NOT NULL AND media_json <> '[]' "
            "AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(m.media_json) THEN m.media_json ELSE '[]' END) item "
            "WHERE item.type='object' AND CASE WHEN item.type='object' THEN json_extract(item.value,'$.media_id') END IS NULL) "
            "ORDER BY ts_ms DESC LIMIT ?", (limit,)).fetchall()
        created: list[int] = []
        for selected in rows:
            added: list[int] = []
            stopped = False
            with self._store._tx() as c:
                r = c.execute("SELECT id,account_id,media_json FROM messages WHERE id=?", (selected["id"],)).fetchone()
                if r is None:
                    continue
                items = _attachment_list(r)
                for item in items:
                    if not isinstance(item, dict) or item.get("media_id") is not None:
                        continue
                    if not self._ingest_allows():
                        log.warning("磁盘 critical 水位:media 行不写(§2.8.8)")
                        stopped = True
                        break
                    origin = {k: item[k] for k in ("url", "wa_path", "file", "ref", "sha256") if item.get(k)}
                    origin["account_id"] = r["account_id"]
                    mid = self._note_in_transaction(c, kind=item.get("kind") or "other", origin=origin,
                                                    message_id=r["id"], status="pending", now_ms=now)
                    item["media_id"], item["state"] = mid, "pending"
                    added.append(mid)
                if added:
                    changed = c.execute("UPDATE messages SET media_json=? WHERE id=? AND media_json=?",
                                        (json.dumps(items, ensure_ascii=False), r["id"], r["media_json"]))
                    if changed.rowcount != 1:
                        raise ValueError("media_reference_revision_changed")
            created.extend(added)
            if stopped:
                return created
        return created

    def policy_for(self, kind: str) -> str:
        return self.DEFAULT_POLICY.get(kind_of(kind), "lazy")

    async def fetch_eager(self, *, limit: int = 20) -> dict[str, int]:
        """把 ``policy=eager`` 的 ``pending`` 行下一轮(§2.8.2「默认立即下载」);``lazy`` 的等 #96 触发。"""
        now = self._clock()
        done = {"fetched": 0, "failed": 0, "skipped": 0}
        eager_kinds = tuple(kind for kind in KINDS if self.policy_for(kind) == "eager")
        if not eager_kinds:
            return done
        eager_placeholders = ",".join("?" for _ in eager_kinds)
        # An interrupted final attempt keeps its row and ends in an explicit failure.
        with self._store._tx() as c:
            c.execute("UPDATE media SET status='failed',fail_reason='download_interrupted',next_attempt_ms=NULL "
                      "WHERE status='pending' AND attempts>=? AND next_attempt_ms<=? AND kind IN (" + eager_placeholders + ")",
                      (self.MAX_AUTO_ATTEMPTS, now, *eager_kinds))
        rows = self._store.con.execute(
            "SELECT id, kind FROM media WHERE attempts<? AND ((status='pending' AND "
            "(next_attempt_ms IS NULL OR next_attempt_ms<=?)) OR (status='failed' AND next_attempt_ms<=?)) "
            "AND kind IN (" + eager_placeholders + ") ORDER BY id LIMIT ?",
            (self.MAX_AUTO_ATTEMPTS, now, now, *eager_kinds, limit * 4)).fetchall()
        for r in rows:
            if self.policy_for(r["kind"]) != "eager":
                done["skipped"] += 1
                continue
            out = await self.fetch_into(int(r["id"]), _automatic=True)
            done["fetched" if out.get("status") == "ready" else "failed"] += 1
            if done["fetched"] >= limit:
                break
        return done


__all__ = ["Downloader", "FakeDownloader", "Fetched", "KINDS", "MAX_BYTES", "MediaFetchError", "MediaStore", "UrllibDownloader",
           "kind_of", "ref_key", "sniff_mime"]
