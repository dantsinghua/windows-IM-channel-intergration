from __future__ import annotations

from ...store.message_merging import MESSAGE_TEXT_REDACTED_PREFIX, NATIVE_MESSAGE_REDACTED_PREFIX
import asyncio
import json
import os
from typing import Any, Optional

from .. import routes_ext2 as extension
from ..http import (
    ApiError, JSONResponse, Request, accepted_job, invalid_field, read_authorized_json,
    reject_invalid,
)
from ..routes_ext2 import _account_or_404, _audit
from ..serialize import json_column


def register(app, agent, P, principal, json_or_empty):

    @app.post(f"{P}/accounts/{{account_id}}/purge")
    async def purge_account(request: Request, account_id: str):
        """#8,级别 **A**(danger,00 §11.17 ① 九项之一):``{confirm:"<id>"}`` → ``202 {job_id}``。

        🔴 **真删,不可逆**:该账号的 ``messages`` / ``sessions`` / ``cursors`` 库行 + ``accounts/<id>/`` 数据目录
        + Vault 条目;**媒体只减 refcount**(P-17),``device_profiles`` 行不动(serialno/mac 永不复用),
        ``accounts`` 行按 #7「id 不复用」保留为墓碑。**须先 #7 软删**(02 #8 逐字「须先 #7」),否则 ``409``。
        进入不可逆阶段后 #108 取消回 ``409 NOT_CANCELLABLE``。
        """
        p, body = await read_authorized_json(request, principal, "admin", json_or_empty)
        row = _account_or_404(agent, p, account_id, include_deleted=True)
        reject_invalid(body.get("confirm") != account_id,
                       "/confirm", "confirm_mismatch", "purge 须带 confirm 且等于账号 id 原文(02 #8 二次确认)")
        if not row.get("deleted_ms"):
            raise ApiError(409, "NOT_APPLICABLE", "须先软删(#7 DELETE /accounts/{id})再 purge", reason="not_soft_deleted")
        request.state.account_id = account_id

        job_id = agent.store.job_create(kind="account_purge", actor=p.actor, account_id=account_id,
                                        params={"confirm": True})

        async def job_body() -> dict[str, Any]:
            fs = _fs(agent)
            path = _account_dir(agent, account_id)
            freed_mb = await agent.run_blocking(fs.du_mb, path) if fs.exists(path) else 0.0
            _mark_irreversible(agent, job_id)                       # ← 这一行之后不可取消(#108)
            deleted = await agent.run_blocking(purge_account_rows, agent, account_id)
            dir_removed = await agent.run_blocking(fs.rmtree, path) if fs.exists(path) else False
            vault_removed = False
            vault = getattr(agent, "vault", None)
            ref = row.get("credential_ref")
            if vault is not None and ref:
                try:
                    delete = getattr(vault, "delete", None)
                    if delete is not None:
                        out = delete(ref)
                        vault_removed = bool(await out) if asyncio.iscoroutine(out) else bool(out)
                except Exception as e:                       # Vault 不可达不该让已删的库行回滚,如实记
                    extension.log.warning("#8 purge 删 Vault 条目失败 account=%s ref=%s: %s", account_id, ref, e)
            return {"account_id": account_id, "deleted": deleted, "dir_removed": dir_removed,
                    "vault_removed": vault_removed, "freed_mb": freed_mb}

        agent.spawn_job(job_id, "account_purge", job_body)
        _audit(agent, p, "account.purge", account_id=account_id, detail={"job_id": job_id})
        return accepted_job(job_id)

    # ================================================================== #16 登出
    @app.post(f"{P}/accounts/{{account_id}}/logout")
    async def logout_account(request: Request, account_id: str):
        """#16,级别 W → ``202``。微信 = WinAgent ``POST /wa/v1/wechat/logout``(P-31:先 WM_CLOSE 再结束进程)。

        执行体查找顺序:①适配器自己的 ``logout(acct)``(有就用);②微信回落到 WinAgent 客户端。
        **QQ 通道无「登出」这个概念**(登录态在容器的 `qq_data` 卷里,要换号走 #99/重装)⇒ ``409 NOT_APPLICABLE``;
        **企点本期没有 UI 登出执行体** ⇒ ``503 NOT_READY(logout_backend_missing)``,**不假装登出过**。
        """
        p = principal(request, "write")
        row = _account_or_404(agent, p, account_id)
        request.state.account_id = account_id
        channel = row["channel"]
        if channel == "qq":
            raise ApiError(409, "NOT_APPLICABLE", "QQ 通道没有「登出」概念(登录态在 qq_data 卷里)",
                           reason="channel_no_logout")
        adapter = agent.adapters.get(channel)
        fn = getattr(adapter, "logout", None) if adapter is not None else None
        if fn is not None:
            await fn(account_id)
            via = "adapter"
        elif channel == "wechat":
            wa = getattr(agent, "winagent", None)
            if wa is None:
                raise ApiError(503, "NOT_READY", "WinAgent 客户端未装配", reason="winagent_missing")
            try:
                status, _body = await wa.request("POST", "/wa/v1/wechat/logout", json={}, timeout_s=15.0, retry=False)
            except Exception as e:
                raise ApiError(503, "NOT_READY", f"WinAgent 不可达:{e}", reason="winagent_offline", retryable=True)
            if status >= 400:
                raise ApiError(503, "NOT_READY", f"WinAgent 回 {status}", reason="winagent_error", retryable=True)
            via = "winagent"
        else:
            raise ApiError(503, "NOT_READY", f"{channel} 通道的登出执行体本期未装配", reason="logout_backend_missing", needs_human=True)
        _audit(agent, p, "account.logout", account_id=account_id, detail={"channel": channel, "via": via})
        return JSONResponse(status_code=202, content={"ok": True, "account_id": account_id, "via": via})


def register_messages(app, agent, P, principal, json_or_empty):
    # ================================================================== #54 消息清理(danger)
    @app.post(f"{P}/messages/purge")
    async def messages_purge(request: Request):
        """#54,级别 **A**(danger,00 §11.17 ① 九项之一):``{account_id, before, mode:'all|text_only'}`` → ``202 {job_id}``。

        ``text_only`` 只清正文与 FTS、保留元数据与媒体引用;``all`` 删行(媒体只减 refcount,与 §2.8.4 同一路径)。
        🔴 本实现额外要求 ``confirm:true``(总控裁决,与 #8 同口径):**没有 `confirm` 一律 `400` 且一行都不删**。
        02 #54 原句是「二次确认由控制台做」,两者的关系见交接「留给文档方」一节。
        """
        p, body = await read_authorized_json(request, principal, "admin", json_or_empty)
        account_id = body.get("account_id")
        reject_invalid(account_id is not None and (not isinstance(account_id, str) or not account_id),
                       "/account_id", "bad_account_id", "account_id 须为非空字符串或省略(省略 = 全部账号)")
        if isinstance(account_id, str):
            _account_or_404(agent, p, account_id, include_deleted=True)
            request.state.account_id = account_id
        mode = body.get("mode") or "all"
        if mode not in extension.MESSAGES_PURGE_MODES:
            raise invalid_field("/mode", "bad_mode", f"mode 须为 {'|'.join(extension.MESSAGES_PURGE_MODES)}")
        before = body.get("before")
        before_ms = _parse_before(before)
        reject_invalid(body.get("confirm") is not True,
                       "/confirm", "confirm_required", "messages/purge 是不可逆清理,须带 confirm:true")

        job_id = agent.store.job_create(kind="messages_purge", actor=p.actor,
                                        account_id=account_id,
                                        params={"mode": mode, "before": before, "account_id": account_id})

        async def job_body() -> dict[str, Any]:
            _mark_irreversible(agent, job_id)                    # ← 这一行之后不可取消(#108)
            return await agent.run_blocking(_purge_messages_rows, account_id, before_ms, mode)

        agent.spawn_job(job_id, "messages_purge", job_body)
        _audit(agent, p, "messages.purge", account_id=account_id,
               detail={"job_id": job_id, "mode": mode, "before": before})
        return accepted_job(job_id)

    def _parse_before(before: Any) -> Optional[int]:
        if before is None or before == "":
            return None
        if isinstance(before, int) and not isinstance(before, bool):
            return before
        if isinstance(before, str):
            from datetime import datetime
            try:
                return int(datetime.fromisoformat(before.replace(" ", "+")).timestamp() * 1000)
            except ValueError:
                pass
        raise ApiError(400, "INVALID_ARGS", "before 须为 ISO 8601 时间或 epoch 毫秒", reason="bad_before",
                       extra={"details": [{"pointer": "/before"}]})

    def _purge_messages_rows(account_id: Optional[str], before_ms: Optional[int], mode: str) -> dict[str, Any]:
        """§2.8.4 同一路径:``all`` 删行(媒体减 refcount)、``text_only`` 只清正文(FTS 由触发器跟着走)。"""
        now = agent.clock()
        filters = [("account_id=?", account_id), ("ts_ms < ?", before_ms)]
        active = [(key, value) for key, value in filters if value is not None]
        cond = " WHERE " + " AND ".join(key for key, _ in active) if active else ""
        params = [value for _, value in active]
        with extension._tx(agent.store) as c:
            rows = c.execute(f"SELECT id, media_json FROM messages{cond}", params).fetchall()
            _scrub_message_copies(c, cond, params, remove=mode == "all", now=now)
            if mode == "text_only":
                n = c.execute(f"UPDATE messages SET text=NULL, text_len=0, reply_json=NULL, asr_text=NULL, raw_ref=NULL{cond}",
                              params).rowcount
                return {"mode": mode, "rows": n, "media_deref": 0}
            deref = dereference_media(c, rows, now)
            n = c.execute(f"DELETE FROM messages{cond}", params).rowcount
        return {"mode": mode, "rows": n, "media_deref": deref}


def _fs(agent) -> Any:
    return getattr(agent, "fs", None) or extension.RealFs()


def _account_dir(agent, account_id: str) -> str:
    """``<data_dir>/accounts/<id>/`` —— 与 `runtime.data_dir()` 同一个落点,但这里只拼路径、不碰 runtime。"""
    return os.path.join(agent.data_dir, "accounts", account_id)

# ================================================================== #8 真删账号数据(danger)
def _mark_irreversible(agent, job_id: str) -> None:
    """#108:``account_purge`` / ``messages_purge`` **进入不可逆阶段**后不可取消(02 #108 逐字)。

        标记落在 ``jobs.params_json.irreversible_since_ms`` 上(作业表本来就按 kind 自定义 params),
        ``POST /jobs/{job_id}/cancel`` 见到它即回 ``409 NOT_CANCELLABLE``。
        """
    now = agent.clock()
    with extension._tx(agent.store) as c:
        row = c.execute("SELECT params_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return
        params = json_column(row, "params_json", {}, indexed=True)
        params["irreversible_since_ms"] = now
        c.execute("UPDATE jobs SET params_json=?, updated_ms=? WHERE job_id=?",
                  (json.dumps(params, ensure_ascii=False), now, job_id))


def dereference_media(connection, rows, now):
    count = 0
    for r in rows:
        items = json_column(r, "media_json", [], indexed=True)
        for it in items:
            mid = it.get("media_id") if isinstance(it, dict) else None
            if mid is None:
                continue
            connection.execute("UPDATE media SET ref_count = MAX(0, ref_count - 1), last_ref_ms=? WHERE id=?", (now, int(mid)))
            count += 1
    return count


def _scrub_message_copies(c, cond, params, *, remove, now, whole_account=None):
    selected = f"SELECT id FROM messages{cond}"
    capture_scope = f"message_id IN ({selected})" if whole_account is None else "account_id=?"
    event_scope = f"json_extract(payload_json,'$.id') IN ({selected})" if whole_account is None else "account_id=?"
    scope = params if whole_account is None else (whole_account,)
    if remove:
        exact_scope = f"id IN ({selected})"
        c.execute(f"""INSERT OR IGNORE INTO settings(key,value_json,updated_ms,updated_by)
            SELECT ? || json_array(account_id,identity_epoch,
                CASE WHEN channel='qq' AND instr(ext_msg_id,'#')>0
                     THEN substr(ext_msg_id,1,instr(ext_msg_id,'#')-1) ELSE ext_msg_id END,
                CASE WHEN channel='qq' THEN ts_ms ELSE NULL END),
                json_quote(id),?,'system:message-purge' FROM messages
            WHERE ({exact_scope}) AND ext_msg_id IS NOT NULL""", (NATIVE_MESSAGE_REDACTED_PREFIX, now, *params))
        c.execute(f"DELETE FROM settings WHERE key IN (SELECT ? || id FROM messages{cond})",
                  (MESSAGE_TEXT_REDACTED_PREFIX, *params))
        # Keep the journal sequence and expiry proof while scrubbing the native fact.
        c.execute(f"""UPDATE native_capture_source
            SET payload_json=json_object('expired',json('true'),'ts_ms',
                COALESCE(json_extract(payload_json,'$.ts_ms'),created_ms)) WHERE {capture_scope}""", scope)
        c.execute(f"""UPDATE events_outbox SET payload_json=json_object(
            'id',json_extract(payload_json,'$.id'),'account_id',account_id,'redacted',json('true')),
            status='delivered',delivered_ms=COALESCE(delivered_ms,?) WHERE event='message' AND ({event_scope})""",
                  (now, *scope))
    else:
        c.execute(f"""INSERT OR IGNORE INTO settings(key,value_json,updated_ms,updated_by)
            SELECT ? || id,'true',?,'system:message-purge' FROM messages{cond}""",
                  (MESSAGE_TEXT_REDACTED_PREFIX, now, *params))
        c.execute(f"""UPDATE native_capture_source SET payload_json=json_set(payload_json,
            '$.text',NULL,'$.text_len',0,'$.reply_json',NULL,'$.asr_text',NULL)
            WHERE ({capture_scope}) AND json_extract(payload_json,'$.expired') IS NOT 1""", scope)
        c.execute(f"""UPDATE events_outbox SET payload_json=json_set(payload_json,
            '$.text',NULL,'$.text_len',0,'$.reply',NULL,'$.asr_text',NULL,'$.raw_ref',NULL)
            WHERE event='message' AND ({event_scope})""", scope)
    # Message notification bodies can also contain the source text in template expansions.
    c.execute(f"""UPDATE mail_outbox SET subject='',body_text='',body_html=NULL,
        status=CASE WHEN status IN ('QUEUED','SENDING','RETRY') THEN 'DISCARDED' ELSE status END
        WHERE kind='message' AND ref_message_id IN ({selected})""", params)


def purge_account_rows(agent, account_id: str) -> dict[str, int]:
    """删该账号的 ``messages`` / ``sessions`` / ``cursors``;**媒体只减 refcount**(P-17),``device_profiles`` 行不动。"""
    now = agent.clock()
    deleted = {"messages": 0, "sessions": 0, "cursors": 0, "media_deref": 0}
    with extension._tx(agent.store) as c:
        rows = c.execute("SELECT id, media_json FROM messages WHERE account_id=?", (account_id,)).fetchall()
        _scrub_message_copies(c, " WHERE account_id=?", (account_id,), remove=True, now=now, whole_account=account_id)
        deleted["media_deref"] = dereference_media(c, rows, now)
        deleted["messages"] = c.execute("DELETE FROM messages WHERE account_id=?", (account_id,)).rowcount
        deleted["sessions"] = c.execute("DELETE FROM sessions WHERE account_id=?", (account_id,)).rowcount
        identity_prefix = account_id + ":identity:"
        deleted["cursors"] = c.execute("DELETE FROM cursors WHERE owner=? OR substr(owner,1,?)=?",
                                       (account_id, len(identity_prefix), identity_prefix)).rowcount
    return deleted
