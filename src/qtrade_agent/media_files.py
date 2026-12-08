from __future__ import annotations
import json
from typing import Any, Optional


_QUALITY_RANK = {"thumb": 1, "hd": 2, "original": 3}


def _valid_quality(value: Any) -> Optional[str]:
    return value if value in _QUALITY_RANK else None


def _merge_origin_quality(raw_origin_json: Optional[str], quality: Optional[str]) -> str:
    q = _valid_quality(quality)
    try:
        origin = json.loads(raw_origin_json or "{}")
    except (TypeError, ValueError):
        origin = {}
    if not isinstance(origin, dict):
        origin = {}
    if q is not None:
        old = _valid_quality(origin.get("quality"))
        if old is None or _QUALITY_RANK[q] >= _QUALITY_RANK[old]:
            origin["quality"] = q
    return json.dumps(origin, ensure_ascii=False)


def _attachment_list(row):
    try:
        items = json.loads(row["media_json"] or "[]")
    except (TypeError, ValueError):
        return []
    return items if isinstance(items, list) else []


class MediaFiles:
    @staticmethod
    def _media_row(connection, media_id):
        return connection.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()

    # ------------------------------------------------------------------ 路径
    def rel_path_for(self, sha256: str, *, now_ms: Optional[int] = None) -> str:
        from . import media
        ym = media.datetime.fromtimestamp((now_ms or self._clock()) / 1000, tz=media.TZ_SHANGHAI).strftime("%Y%m")
        return f"media/{ym}/{sha256}"

    def abs_path(self, rel_path: str) -> str:
        from . import media
        return media.os.path.join(self.media_dir, rel_path.removeprefix("media/"))

    # ------------------------------------------------------------------ 查/建行
    def by_sha256(self, sha256: str) -> Optional[dict[str, Any]]:
        r = self._store.con.execute("SELECT * FROM media WHERE sha256=?", (sha256,)).fetchone()
        return dict(r) if r else None

    def get(self, media_id: int) -> Optional[dict[str, Any]]:
        r = self._media_row(self._store.con, media_id)
        return dict(r) if r else None

    def note(self, *, kind: str, origin: dict[str, Any], message_id: Optional[str] = None,
             status: str = "pending", now_ms: Optional[int] = None) -> Optional[int]:
        """`lazy` 路径:**只记引用**(此时还没有 sha256),回 ``media.id``;磁盘 critical 时不写、回 ``None``。"""
        from . import media
        if not self._ingest_allows():
            media.log.warning("磁盘 critical 水位:media 行不写(§2.8.8)")
            return None
        now = now_ms or self._clock()
        with self._store._tx() as c:
            return self._note_in_transaction(c, kind=kind, origin=origin, message_id=message_id,
                                             status=status, now_ms=now)

    @staticmethod
    def _note_in_transaction(connection, *, kind: str, origin: dict[str, Any],
                             message_id: Optional[str], status: str, now_ms: int) -> int:
        from . import media
        cur = connection.execute("INSERT INTO media(kind, status, origin_json, first_message_id, ref_count, first_seen_ms) "
                                 "VALUES (?,?,?,?,0,?)",
                                 (media.kind_of(kind), status, json.dumps(origin, ensure_ascii=False), message_id, now_ms))
        return int(cur.lastrowid)

    # ------------------------------------------------------------------ 落盘
    def put_bytes(self, data: bytes, *, kind: str, origin: dict[str, Any], message_id: Optional[str] = None,
                  now_ms: Optional[int] = None) -> dict[str, Any]:
        """把已经拿到手的字节落盘 + 写 ``media`` 行;返回 ``{media_id, sha256, status, rel_path, mime, size}``。

        已存在同 ``sha256`` 的 ready 行 ⇒ 直接复用(去重,P-17),只 ``ref_count+1``。
        """
        from . import media
        now = now_ms or self._clock()
        k = media.kind_of(kind)
        if len(data) > media.MAX_BYTES[k]:
            mid = self.note(kind=k, origin=origin, message_id=message_id, status="skipped_oversize", now_ms=now)
            return {"media_id": mid, "status": "skipped_oversize", "size": len(data), "sha256": None}
        sha = media.hashlib.sha256(data).hexdigest()
        hit = self.by_sha256(sha)
        if hit and hit["status"] == "ready":
            with self._store._tx() as c:
                c.execute('UPDATE media SET ref_count=ref_count+1,last_ref_ms=? WHERE id=?', (now, hit['id']))
                self._associate_ready(c, message_id, origin, int(hit['id']), sha, hit['mime'], hit['size'], now)
            return {"media_id": int(hit["id"]), "sha256": sha, "status": "ready", "rel_path": hit["rel_path"],
                    "mime": hit["mime"], "size": hit["size"], "deduped": True}
        rel = self.rel_path_for(sha, now_ms=now)
        self._write_file(rel, data)
        mime = media.sniff_mime(data[:16])
        with self._store._tx() as c:
            if hit:
                c.execute("UPDATE media SET sha256=?, mime=?, size=?, rel_path=?, status='ready', ready_ms=?, "
                          "ref_count=ref_count+1, last_ref_ms=? WHERE id=?",
                          (sha, mime, len(data), rel, now, now, hit["id"]))
                mid = int(hit["id"])
            else:
                cur = c.execute("INSERT INTO media(sha256, kind, mime, size, rel_path, status, origin_json, "
                                "first_message_id, ref_count, first_seen_ms, ready_ms, last_ref_ms) "
                                "VALUES (?,?,?,?,?,'ready',?,?,1,?,?,?)",
                                (sha, k, mime, len(data), rel, json.dumps(origin, ensure_ascii=False),
                                 message_id, now, now, now))
                mid = int(cur.lastrowid)
            self._associate_ready(c, message_id, origin, mid, sha, mime, len(data), now)
        return {"media_id": mid, "sha256": sha, "status": "ready", "rel_path": rel, "mime": mime, "size": len(data)}

    def _associate_ready(self, c, message_id, origin, mid, sha, mime, size, now):
        quality = _valid_quality(origin.get("quality")) if isinstance(origin, dict) else None
        if message_id:
            row = c.execute('SELECT media_json FROM messages WHERE id=?', (message_id,)).fetchone()
            if row:
                items = json.loads(row[0] or '[]')
                for item in items:
                    refs = {k: item[k] for k in ('ref','file','url','wa_path') if item.get(k)}
                    if item.get('media_id') == mid or (refs and all(origin.get(k) == v for k,v in refs.items())):
                        item.update(media_id=mid, sha256=sha, mime=mime, size=size, state='ready')
                        if quality in ('original', 'hd'):
                            item['quality'] = quality
                c.execute('UPDATE messages SET media_json=? WHERE id=?', (json.dumps(items, ensure_ascii=False), message_id))
        self._delivery_ready(c, mid, now)

    def _delivery_ready(self, c, mid, now):
        from .mail.delivery import obligation_in_tx, plan_for
        plan = plan_for(self._store)
        if plan.cfg is None:
            return
        rows = c.execute("SELECT DISTINCT m.id FROM messages m,json_each(m.media_json) a "
                         "WHERE json_extract(a.value,'$.media_id')=?", (mid,)).fetchall()
        for row in rows:
            obligation_in_tx(self._store, c, row['id'], plan, now, original=True)

    def _write_file(self, rel_path: str, data: bytes) -> None:
        """先写 ``media/tmp/``、``fsync`` 后 ``rename`` 进月份目录(C-09)—— 半截文件不会被当成 ready。"""
        from . import media
        final = self.abs_path(rel_path)
        tmp_dir = media.os.path.join(self.media_dir, "tmp")
        media.os.makedirs(tmp_dir, exist_ok=True)
        media.os.makedirs(media.os.path.dirname(final), exist_ok=True)
        tmp = media.os.path.join(tmp_dir, media.os.path.basename(final) + ".part")
        with self.write_guard("media.write_file"):
            try:
                with open(tmp, "wb") as f:
                    f.write(data)
                    f.flush()
                    media.os.fsync(f.fileno())
            except BaseException:
                with media.suppress(OSError):
                    media.os.unlink(tmp)                      # 盘满时半截 .part 不留着继续占地方
                raise
            media.os.replace(tmp, final)

    # ------------------------------------------------------------------ 下载(#96 懒加载 / eager 策略)
    async def fetch_into(self, media_id: int, *, now_ms: Optional[int] = None,
                         _automatic: bool = False) -> dict[str, Any]:
        """把一条 ``pending`` 的 media 行下载落盘。磁盘 high 水位起**不下载**(只回当前态,不算失败)。"""
        from . import media
        row = self.get(media_id)
        if row is None:
            return {"media_id": media_id, "status": "failed", "fail_reason": "not_found"}
        if row["status"] in ("ready", "skipped_oversize"):
            return {"media_id": media_id, "status": row["status"], "sha256": row["sha256"]}
        if not self._disk_allows():
            return {"media_id": media_id, "status": "pending", "fail_reason": "disk_high_watermark"}
        if self._dl is None:
            return {"media_id": media_id, "status": "pending", "fail_reason": "downloader_not_wired"}
        now = now_ms or self._clock()
        with self._store._tx() as c:
            current = self._media_row(c, media_id)
            if current is None:
                return {"media_id": media_id, "status": "failed", "fail_reason": "not_found"}
            row = dict(current)
            if row["status"] in ("ready", "skipped_oversize"):
                return {"media_id": media_id, "status": row["status"], "sha256": row["sha256"]}
            if _automatic and (self.policy_for(row["kind"]) != "eager"
                    or row["attempts"] >= self.MAX_AUTO_ATTEMPTS
                    or (row["next_attempt_ms"] is not None and row["next_attempt_ms"] > now)
                    or (row["status"] == "failed" and row["next_attempt_ms"] is None)):
                return {"media_id": media_id, "status": row["status"], "fail_reason": row["fail_reason"]}
            attempt = int(row["attempts"]) + 1
            lease_until = now + self.DOWNLOAD_LEASE_MS
            c.execute("UPDATE media SET status='pending',attempts=?,next_attempt_ms=? WHERE id=?",
                      (attempt, lease_until, media_id))

        def owns_download(current):
            return (current is not None and current["status"] == "pending"
                    and current["attempts"] == attempt and current["next_attempt_ms"] == lease_until
                    and self._clock() < lease_until)

        def current_result(current):
            if current is None:
                return {"media_id": media_id, "status": "failed", "fail_reason": "not_found"}
            return {"media_id": media_id, **{k: current[k] for k in ("status", "sha256", "fail_reason", "next_attempt_ms")}}

        origin = json.loads(row["origin_json"] or "{}")
        k = media.kind_of(row["kind"])
        try:
            got = await self._dl.fetch(origin, max_bytes=media.MAX_BYTES[k])
        except media.MediaFetchError as error:
            got = media.Fetched(False, reason=error.reason, retryable=error.retryable)
        except Exception as error:
            got = media.Fetched(False, reason="downloader:" + type(error).__name__,
                          retryable=isinstance(error, (OSError, TimeoutError)))
        if not got.ok:
            status = "skipped_oversize" if got.reason == "oversize" else "failed"
            next_attempt = None
            if (status == "failed" and getattr(got, "retryable", False) is True
                    and attempt < self.MAX_AUTO_ATTEMPTS):
                next_attempt = self._clock() + min(self.RETRY_MAX_MS, self.RETRY_BASE_MS * (2 ** (attempt - 1)))
            with self._store._tx() as c:
                current = self._media_row(c, media_id)
                if not owns_download(current):
                    return current_result(current)
                if got.reason == "wechat_media_thumbnail_only":
                    updated_origin = _merge_origin_quality(current["origin_json"], "thumb")
                    c.execute("UPDATE media SET status=?, fail_reason=?, next_attempt_ms=?, size=COALESCE(?, size), origin_json=? "
                              "WHERE id=? AND attempts=? AND status='pending' AND next_attempt_ms=?",
                              (status, got.reason[:200], next_attempt, got.declared_size, updated_origin,
                               media_id, attempt, lease_until))
                else:
                    c.execute("UPDATE media SET status=?, fail_reason=?, next_attempt_ms=?, size=COALESCE(?, size) "
                              "WHERE id=? AND attempts=? AND status='pending' AND next_attempt_ms=?",
                              (status, got.reason[:200], next_attempt, got.declared_size, media_id, attempt, lease_until))
            return {"media_id": media_id, "status": status, "fail_reason": got.reason,
                    "next_attempt_ms": next_attempt}
        # 🔴 **就地把这一行标 ready**,不能再走 `put_bytes` 建新行 —— `media.sha256` 上有唯一索引,
        # 同一内容插第二行会 `UNIQUE constraint failed`(而 `pending` 行的 sha256 是 NULL,查不到自己)。
        sha = media.hashlib.sha256(got.data).hexdigest()
        mime = media.sniff_mime(got.data[:16])
        quality = _valid_quality(getattr(got, "quality", None))
        staged_path = None
        while True:
            with self._store._tx() as c:
                current = self._media_row(c, media_id)
                if not owns_download(current):
                    return current_result(current)
                dup = c.execute("SELECT * FROM media WHERE sha256=? AND id<>?", (sha, media_id)).fetchone()
                if staged_path is not None:
                    target_id = int(dup["id"]) if dup is not None else media_id
                    target_row = dup if dup is not None else current
                    completed_at = self._clock()
                    if completed_at >= lease_until:
                        return current_result(current)
                    linked = self._ready_message_links(c, media_id, target_id, sha, mime, len(got.data), quality=quality)
                    extra_refs = max(linked, int(current["ref_count"] or 0), 1) if dup is not None else 1
                    updated_origin = (_merge_origin_quality(target_row["origin_json"], quality)
                                      if quality in ("original", "hd") else target_row["origin_json"])
                    c.execute("UPDATE media SET sha256=?, mime=?, size=?, rel_path=?, status='ready', ready_ms=?, "
                              "ref_count=ref_count+?, last_ref_ms=?, fail_reason=NULL, next_attempt_ms=NULL, origin_json=? WHERE id=?",
                              (sha, mime, len(got.data), staged_path, completed_at, extra_refs, completed_at, updated_origin, target_id))
                    if dup is not None:
                        c.execute("DELETE FROM media WHERE id=? AND attempts=? AND status='pending' AND next_attempt_ms=?",
                                  (media_id, attempt, lease_until))
                    self._delivery_ready(c, target_id, completed_at)
                    result = {"media_id": target_id, "sha256": sha, "status": "ready", "rel_path": staged_path,
                              "mime": mime, "size": len(got.data)}
                    if quality in ("original", "hd"):
                        result["quality"] = quality
                    if dup is not None:
                        result["deduped"] = True
                    return result
            # File writes and disk-full cleanup stay outside the Store transaction.
            # The next transaction rechecks the lease before any attachment or row changes.
            staged_path = self.rel_path_for(sha, now_ms=self._clock())
            self._write_file(staged_path, got.data)

    @staticmethod
    def _ready_message_links(connection, previous_id: int, media_id: int, sha: str,
                             mime: str, size: int, *, quality: Optional[str] = None) -> int:
        """Keep message references and content deduplication in one transaction."""
        rows = connection.execute(
            "SELECT id,media_json FROM messages WHERE media_json LIKE ? OR media_json LIKE ?",
            ('%"media_id": ' + str(previous_id) + '%', '%"media_id":' + str(previous_id) + '%')).fetchall()
        linked = 0
        for row in rows:
            items = _attachment_list(row)
            before = linked
            for item in items:
                if isinstance(item, dict) and type(item.get("media_id")) is int and item["media_id"] == previous_id:
                    item.update(media_id=media_id, state="ready", sha256=sha, mime=mime, size=size)
                    if quality in ("original", "hd"):
                        item["quality"] = quality
                    linked += 1
            if linked != before:
                connection.execute("UPDATE messages SET media_json=? WHERE id=?",
                                   (json.dumps(items, ensure_ascii=False), row["id"]))
        return linked

    # ------------------------------------------------------------------ 引用计数
    def add_ref(self, media_id: int, *, now_ms: Optional[int] = None) -> None:
        now = now_ms or self._clock()
        with self._store._tx() as c:
            c.execute("UPDATE media SET ref_count=ref_count+1, last_ref_ms=? WHERE id=?", (now, media_id))

    def read_file(self, media_id: int) -> Optional[bytes]:
        """#50/#55 取用:``ready`` 且文件在才给字节;到期删文件后是 ``expired``(回 ``None``,端点回 410)。"""
        row = self.get(media_id)
        if row is None or row["status"] != "ready" or not row["rel_path"]:
            return None
        try:
            with open(self.abs_path(row["rel_path"]), "rb") as f:
                return f.read()
        except OSError:
            return None
