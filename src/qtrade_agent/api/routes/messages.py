from __future__ import annotations
import asyncio
import json
from typing import Any, Optional

from .. import routes_ext2 as extension
from ...ids import ulid
from ..auth import Principal, require_account
from ..http import (
    ApiError, JSONResponse, Request, Response, read_authorized_json, reject_invalid,
    require_found,
)
from ..routes_ext2 import _account_or_404, _audit
from ..serialize import json_column, session_view


def visible_message(agent, p, message_id):
    row = agent.store.get_message_full(message_id)
    if row is None or not p.allows_account(row["account_id"]):
        raise ApiError(404, "TARGET_NOT_FOUND", f"消息不存在:{message_id}")
    return row


def message_media_item(row, message_id, idx):
    items = json_column(row, "media_json", [])
    if idx < 0 or idx >= len(items):
        raise ApiError(404, "TARGET_NOT_FOUND", f"消息 {message_id} 没有第 {idx} 个媒体")
    return items[idx]


def register_media(app, prefix, agent, _principal):
    # ------------------------------------------------------------------ #96~#101 媒体与运行时动作
    @app.post(f"{prefix}/messages/{{message_id}}/media/{{idx}}/fetch")
    async def fetch_media(request: Request, message_id: str, idx: int):
        """#96,级别 W:触发懒加载媒体下载,立即回 ``{media_id, sha256?, state}``;已就绪直接带 ``sha256``。"""
        p = _principal(request, "write")
        row = visible_message(agent, p, message_id)
        item = message_media_item(row, message_id, idx)
        mid = item.get("media_id")
        if mid is None:
            mid = agent.media.note(kind=item.get("kind") or "other",
                                   origin={k: item[k] for k in ("url", "wa_path", "file", "ref") if k in item},
                                   message_id=message_id)
            if mid is None:
                raise ApiError(507, "DISK_FULL", "磁盘 critical 水位,暂停媒体入库", reason="disk_critical", needs_human=True)
        out = await agent.media.fetch_into(int(mid))
        return {"ok": True, "media_id": out.get("media_id"), "sha256": out.get("sha256"), "state": out.get("status"),
                "fail_reason": out.get("fail_reason")}

    @app.get(f"{prefix}/media/{{sha256}}")
    async def get_media(request: Request, sha256: str):
        """#55:按 hash 取媒体字节;到期删了文件(``expired``)→ **410**。"""
        _principal(request, "read")
        row = require_found(agent.media.by_sha256(sha256), "媒体不存在:", sha256)
        data = agent.media.read_file(int(row["id"]))
        if data is None:
            raise ApiError(410, "TARGET_NOT_FOUND", "媒体文件已按保留期删除", reason="expired")
        return Response(content=data, media_type=row["mime"] or "application/octet-stream")


def register_sessions(app, agent, P, principal, json_or_empty):
    # ================================================================== #27 / #27b 单会话
    def _session_or_404(p: Principal, account_id: str, sid: str) -> dict[str, Any]:
        _account_or_404(agent, p, account_id)
        row = agent.store.con.execute("SELECT * FROM sessions WHERE id=? AND account_id=?", (sid, account_id)).fetchone()
        return dict(require_found(row, "会话不存在:", sid))

    @app.get(f"{P}/accounts/{{account_id}}/sessions/{{sid}}")
    async def get_session(request: Request, account_id: str, sid: str):
        """#27b(**02 只给了 `PATCH` 半**,同上一批 #79b/#85b/#86b 的做法补一个只读兄弟端点):单会话详情 ``Session``。"""
        p = principal(request, "read")
        request.state.account_id = account_id
        return {"ok": True, "data": session_view(_session_or_404(p, account_id, sid))}

    @app.patch(f"{P}/accounts/{{account_id}}/sessions/{{sid}}")
    async def patch_session(request: Request, account_id: str, sid: str):
        """#27,级别 W:``{muted?, capture_text?, retention_days?, media_policy?}`` → ``Session``。

        ``retention_days > 30`` 按 E-18 与 #22 同口径回 ``400``;键集外的字段一律 ``400 bad_field``
        (静默忽略会让用户以为改过了)。
        """
        p, body = await read_authorized_json(request, principal, "write", json_or_empty)
        old = _session_or_404(p, account_id, sid)
        request.state.account_id = account_id
        allowed = {"muted", "capture_text", "retention_days", "media_policy"}
        bad = sorted(set(body) - allowed)
        if bad:
            raise ApiError(400, "INVALID_ARGS", f"不支持的字段:{','.join(bad)}", reason="bad_field",
                           extra={"details": [{"pointer": f"/{k}"} for k in bad]})
        cols: dict[str, Any] = {}
        if "muted" in body:
            reject_invalid(not isinstance(body["muted"], bool), "/muted", "bad_muted", "muted 须为布尔")
            cols["muted"] = 1 if body["muted"] else 0
        if "capture_text" in body:
            v = body["capture_text"]
            reject_invalid(v is not None and not isinstance(v, bool),
                           "/capture_text", "bad_capture_text", "capture_text 须为布尔或 null(null=跟账号)")
            cols["capture_text"] = None if v is None else (1 if v else 0)
        if "retention_days" in body:
            v = body["retention_days"]
            reject_invalid(v is not None and (not isinstance(v, int) or isinstance(v, bool) or v <= 0 or v > 30),
                           "/retention_days", "bad_retention_days", "retention_days 须为 1~30 的整数或 null(E-18)")
            cols["retention_days"] = v
        if "media_policy" in body:
            v = body["media_policy"]
            reject_invalid(v is not None and not isinstance(v, dict),
                           "/media_policy", "bad_media_policy", "media_policy 须为对象或 null")
            cols["media_policy_json"] = None if v is None else json.dumps(v, ensure_ascii=False)
        now = agent.clock()
        if cols:
            sets = ", ".join(f"{k}=?" for k in cols)
            with extension._tx(agent.store) as c:
                c.execute(f"UPDATE sessions SET {sets}, updated_ms=? WHERE id=? AND account_id=?",
                          [*cols.values(), now, sid, account_id])
        _audit(agent, p, "session.patch", account_id=account_id, detail={"session_id": sid, "changed": sorted(cols)})
        return {"ok": True, "data": session_view(_session_or_404(p, account_id, sid) if cols else old)}


def register_asr(app, agent, P, principal):
    # ================================================================== #53 语音转文字
    @app.post(f"{P}/messages/{{message_id}}/asr")
    async def message_asr(request: Request, message_id: str):
        """#53,级别 W:触发 ``voice_to_text``(A.4)→ ``202 {trace_id}``;结果回写 ``asr_text`` / ``asr_state``,
        ``text_source='asr'`` **只在原消息无文本时**才写 ``text``。

        🔴 00 §11.13 [NOLLM]:**全程序只有这里用多模态**。执行体经可注入 ``agent.asr_backend``;
        缺省未注入 ⇒ ``503 NOT_READY(asr_backend_missing)``,**本端点自己不出网**。
        """
        p = principal(request, "write")
        row = visible_message(agent, p, message_id)
        require_account(p, row["account_id"])
        request.state.account_id = row["account_id"]
        if row["type"] != "voice":
            raise ApiError(409, "NOT_APPLICABLE", f"消息类型 {row['type']} 不是语音", reason="not_voice")
        if row.get("asr_state") == "pending":
            raise ApiError(409, "RESOURCE_EXHAUSTED", "该消息的转写已在进行中", reason="asr_in_progress")
        items = json_column(row, "media_json", [])
        voice = next((it for it in items if isinstance(it, dict) and it.get("media_id") is not None), None)
        if voice is None:
            raise ApiError(409, "NOT_APPLICABLE", "该语音消息没有可转写的媒体行", reason="no_media")
        backend: Optional[extension.AsrBackend] = getattr(agent, "asr_backend", None)
        if backend is None:
            raise ApiError(503, "NOT_READY", "asr_backend_missing:语音转写执行体本期未装配(00 §11.13 只此一处用多模态)",
                           reason="asr_backend_missing", needs_human=True)
        mid = int(voice["media_id"])
        info = agent.media.get(mid) or {}
        if info.get("status") != "ready" or not info.get("rel_path"):
            raise ApiError(409, "NOT_APPLICABLE", f"媒体当前状态 {info.get('status')},先用 #96 下载", reason="media_not_ready")
        trace_id = ulid(agent.clock())
        if not _asr_set(message_id, state="pending"):
            raise ApiError(409, "NOT_APPLICABLE", "消息正文已清理", reason="message_text_redacted")

        async def run() -> None:
            try:
                out = await backend.transcribe(path=agent.media.abs_path(str(info["rel_path"])),
                                               mime=info.get("mime"), media_id=mid)
                text = str((out or {}).get("text") or "")
                conf = (out or {}).get("confidence")
                _asr_set(message_id, state="done", text=text, confidence=conf,
                         fill_text=not (row.get("text") or "").strip())
            except Exception as e:
                extension.log.warning("#53 转写失败 message=%s: %s", message_id, e)
                _asr_set(message_id, state="failed")

        asyncio.create_task(run(), name=f"asr:{message_id}")
        _audit(agent, p, "message.asr", account_id=row["account_id"], detail={"message_id": message_id, "trace_id": trace_id})
        return JSONResponse(status_code=202, content={"ok": True, "trace_id": trace_id, "accepted": True,
                                                      "message_id": message_id})

    def _asr_set(message_id: str, *, state: str, text: Optional[str] = None, confidence: Any = None,
                 fill_text: bool = False) -> bool:
        """回写 ``asr_state`` / ``asr_text`` / ``asr_confidence``;``fill_text`` 时另把 ``text`` 与 ``text_source='asr'`` 写上。"""
        with extension._tx(agent.store) as c:
            if agent.store.message_text_redacted(message_id, connection=c):
                return False
            changed = c.execute("UPDATE messages SET asr_state=?, asr_text=COALESCE(?, asr_text), "
                                "asr_confidence=COALESCE(?, asr_confidence) WHERE id=?",
                                (state, text, float(confidence) if isinstance(confidence, (int, float)) else None, message_id)).rowcount
            if changed and fill_text and text:
                c.execute("UPDATE messages SET text=?, text_len=?, text_source='asr' WHERE id=?",
                          (text, len(text), message_id))
            return bool(changed)


def register_media_access(app, agent, P, principal):
    # ================================================================== #50 媒体字节流
    @app.get(f"{P}/messages/{{message_id}}/media/{{idx}}")
    async def get_message_media(request: Request, message_id: str, idx: int):
        """#50,级别 R:**二进制**;``lazy`` 未下载则触发下载(阻塞 ≤10 s,否则 ``202`` 让客户端重试);
        ``skipped_oversize`` → ``413``;已按 ``media_days`` 到期删除(``expired``,E-10)→ ``410``。

        ``Content-Type`` 取 ``media.mime``(按字节头识别的那个,不是来源声明的)。懒下载复用既有 ``media.fetch_into``。
        """
        p = principal(request, "read")
        row = visible_message(agent, p, message_id)
        raw = message_media_item(row, message_id, idx)
        item = raw if isinstance(raw, dict) else {}
        mid = item.get("media_id")
        if mid is None:
            raise ApiError(404, "TARGET_NOT_FOUND", "该媒体还没有 media 行(先用 #96 fetch 触发入库)",
                           reason="media_not_noted")
        info = agent.media.get(int(mid)) or {}
        status = info.get("status")
        if status in ("pending", "failed", None):
            try:
                out = await asyncio.wait_for(agent.media.fetch_into(int(mid)), timeout=10.0)
            except asyncio.TimeoutError:
                return JSONResponse(status_code=202, content={"ok": True, "media_id": int(mid), "state": "pending",
                                                              "hint": "下载中,请稍后重试"})
            status = out.get("status")
            info = agent.media.get(int(mid)) or info
        if status == "skipped_oversize":
            raise ApiError(413, "INVALID_ARGS", "媒体超过大小上限,未下载", reason="skipped_oversize")
        if status == "expired":
            raise ApiError(410, "TARGET_NOT_FOUND", "媒体文件已按保留期删除(E-10)", reason="expired")
        if status != "ready":
            raise ApiError(503, "NOT_READY", f"媒体当前状态 {status},取不到字节", reason="media_not_ready",
                           retryable=True, extra={"fail_reason": info.get("fail_reason")})
        data = await asyncio.to_thread(agent.media.read_file, int(mid))
        if data is None:
            raise ApiError(410, "TARGET_NOT_FOUND", "媒体文件已不在盘上", reason="expired")
        return Response(content=data, media_type=info.get("mime") or "application/octet-stream",
                        headers={"X-QT-Media-Id": str(mid), "X-QT-Sha256": str(info.get("sha256") or "")})
