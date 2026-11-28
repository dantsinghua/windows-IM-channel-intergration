from __future__ import annotations
import asyncio
import json
import os
from typing import Any

from .audit import record_api_audit
from .. import routes_ext as extension, routes_ext2 as jobs_api
from ...events import iso8601
from ..auth import require_account
from ..http import (
    ApiError, Request, Response, accepted_job, invalid_field, read_authorized_json,
    reject_invalid, require_found,
)
from ..routes_ext import _audit
from ..routes_ext2 import _audit as audit_downloads, job_is_irreversible
from ..serialize import csv_rows, json_column, message_view


def register(app, prefix, agent, _principal):
    CLEANUP_DEDUP_MS = 60_000      # R6-24 #109:60 s 防重

    @app.post(f"{prefix}/system/cleanup/run")
    async def system_cleanup_run(request: Request):
        """#109,级别 W → ``202 {job_id}``(``jobs.kind='system_cleanup'``)。**只删本地**已过保留期的数据与临时文件,
        绝不删远端邮件(基线 §11.11 R4-2;真删服务器邮件走 #64 ``mail_cleanup``)。"""
        p = _principal(request, "write")
        now = agent.clock()
        inflight = agent.store.job_inflight("system_cleanup")
        last = agent.store.job_last("system_cleanup")
        if inflight is not None:
            raise ApiError(409, "RESOURCE_EXHAUSTED", "已有全量清理在跑", reason="cleanup_in_progress",
                           extra={"job_id": inflight["job_id"]})
        if last is not None and now - int(last["created_ms"]) < CLEANUP_DEDUP_MS:
            raise ApiError(409, "RESOURCE_EXHAUSTED", "60 秒内已跑过一次全量清理", reason="cleanup_too_frequent",
                           extra={"job_id": last["job_id"]})
        job_id = agent.store.job_create(kind="system_cleanup", actor=p.actor, params={"trigger": "manual"}, now_ms=now)
        agent.spawn_job(job_id, "system_cleanup", agent.cleanup_job_body)
        return accepted_job(job_id)

    @app.get(f"{prefix}/jobs/{{job_id}}")
    async def get_job(request: Request, job_id: str):
        """#107:凡 ``202 {job_id}`` 的端点统一用这套查(§3.4.9 R-21)。

        🔴 **出参的时间键是 `*_at`(ISO 8601 带时区偏移)**,不是库列的 `*_ms` —— 02 #107 逐字定死
        ``created_at/updated_at/expires_at``,00 §6/§7 也明写「API 与事件的时间一律 ISO 8601」;
        毫秒整数只活在 ``jobs`` 表的列上(联调交接 S-05)。``actor/attempt_count/params/account_id``
        是 02 没列但对排障有用的补充键,原样保留。
        """
        _principal(request, "read")
        row = require_found(agent.store.job_get(job_id), "作业不存在:", job_id)
        row["params"] = json.loads(row.pop("params_json") or "{}")
        row["result"] = json.loads(row.pop("result_json") or "null")
        row["error"] = json.loads(row.pop("error_json") or "null")
        for col, key in (("created_ms", "created_at"), ("updated_ms", "updated_at"), ("expires_ms", "expires_at")):
            ms = row.pop(col, None)
            row[key] = iso8601(ms) if ms is not None else None
        return {"ok": True, "data": row}

    @app.post(f"{prefix}/jobs/{{job_id}}/cancel")
    async def cancel_job(request: Request, job_id: str):
        """#108,级别 W:取消 ``queued/running`` 作业;**不可取消的终态 → 409**(00 §11.21 [JOB])。"""
        p = _principal(request, "write")
        row = require_found(agent.store.job_get(job_id), "作业不存在:", job_id)
        if row["state"] not in ("queued", "running"):
            raise ApiError(409, "NOT_CANCELLABLE", f"作业已处于终态 {row['state']},不可取消", reason="job_terminal",
                           extra={"job_id": job_id, "state": row["state"]})
        # 02 #108 逐字:`account_purge`/`wechat_reinstall` 进入**不可逆阶段**后 `409 NOT_CANCELLABLE`
        # (判据由 routes_ext2 的 `_mark_irreversible` 打在 params 上;`messages_purge` 同理)
        if job_is_irreversible(row):
            raise ApiError(409, "NOT_CANCELLABLE", f"{row['kind']} 已进入不可逆阶段,不可取消", reason="irreversible",
                           extra={"job_id": job_id, "state": row["state"]})
        cancelled_task = await agent.cancel_job(job_id)          # 在跑的 task 真 cancel(`job` 事件由作业体收尾时发)
        if not cancelled_task:
            agent.events.emit("job", payload={"job_id": job_id, "kind": row["kind"], "state": "cancelled"})
        record_api_audit(agent, p, "job.cancel", {"job_id": job_id, "kind": row["kind"]})
        return {"ok": True, "job_id": job_id, "state": "cancelled"}

    @app.post(f"{prefix}/accounts/{{account_id}}/calibrate")
    async def calibrate_account(request: Request, account_id: str):
        """#25,级别 A:**单账号**自校准 → ``202 {job_id}``,结果写 ``resource_pools.calibration_json``(与 #71 全局校准并存)。

        单账号只量该账号所在通道的 ``quota_mb``(04 §2.5.3 的「running 稳定 ≥10min 后取 p95」),
        不动 ``wsl/windows`` 的 total/reserved —— 那是整机量,归 #71。
        """
        p = _principal(request, "admin")
        require_account(p, account_id)
        row = agent.accounts.get(account_id)
        request.state.account_id = account_id
        job_id = agent.store.job_create(kind="resources_calibrate", actor=p.actor, account_id=account_id,
                                        params={"scope": "account", "channel": row["channel"]})
        agent.spawn_job(job_id, "resources_calibrate",
                        lambda: agent.calibrate_job_body(job_id, account_id=account_id, channel=row["channel"]))
        return accepted_job(job_id)


def register_export(app, agent, P, principal, json_or_empty):
    # ================================================================== #51 消息导出
    def _export_write(job_id: str, fmt: str, rows: list[dict[str, Any]], out_path: str) -> dict[str, Any]:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        views = [message_view(r) for r in rows]
        if fmt == "jsonl":
            with open(out_path, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(view, ensure_ascii=False) + "\n" for view in views)
        else:
            cols = ("id", "ext_msg_id", "account_id", "channel", "dir", "type", "state", "ts", "received_at",
                    "sender", "session", "text", "source", "trace_id")
            def cell(value):
                return json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
            text = csv_rows(cols, ([cell(view.get(column)) for column in cols] for view in views))
            with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
                f.write(text)
        return {"rows": len(views), "bytes": os.path.getsize(out_path), "file_path": out_path}

    @app.post(f"{P}/messages/export")
    async def messages_export(request: Request):
        """#51,级别 R:``{fmt:'jsonl|csv|eml', with_media:'none|zip', filter:{…#48 的过滤}}`` → ``202 {job_id}``
        (``jobs.kind='messages_export'``,§2.8.7);产物路径经 #107 的 ``result.file_path`` 取。

        ⚠️ ``fmt='eml'`` 与 ``with_media='zip'`` 本期**没有执行体** ⇒ 一律 ``400`` 并写明,不静默降级成别的格式。
        """
        p, body = await read_authorized_json(request, principal, "read", json_or_empty)
        fmt = body.get("fmt") or "jsonl"
        if fmt not in extension.MESSAGES_EXPORT_FMTS:
            raise invalid_field("/fmt", "bad_fmt", f"fmt 须为 {'|'.join(extension.MESSAGES_EXPORT_FMTS)}")
        if fmt not in extension.MESSAGES_EXPORT_IMPLEMENTED:
            raise invalid_field("/fmt", "fmt_not_implemented",
                                f"fmt='{fmt}' 本期未实现(可用:{'|'.join(extension.MESSAGES_EXPORT_IMPLEMENTED)})")
        with_media = body.get("with_media") or "none"
        reject_invalid(with_media not in ("none", "zip"), "/with_media", "bad_with_media", "with_media 须为 none|zip")
        reject_invalid(with_media == "zip",
                       "/with_media", "with_media_not_implemented", "with_media='zip' 本期未实现(媒体打包执行体缺)")
        flt = body.get("filter") or {}
        reject_invalid(not isinstance(flt, dict), "/filter", "bad_filter", "filter 须为对象")
        aid = flt.get("account_id")
        if isinstance(aid, str):
            require_account(p, aid)

        job_id = agent.store.job_create(kind="messages_export", actor=p.actor, account_id=aid if isinstance(aid, str) else None,
                                        params={"fmt": fmt, "with_media": with_media, "filter": flt})

        async def job_body() -> dict[str, Any]:
            rows: list[dict[str, Any]] = []
            before = None
            while True:
                page, _slow = await agent.run_blocking(
                    lambda: agent.store.query_messages(
                        account_id=flt.get("account_id"), session_id=flt.get("session_id"), dir=flt.get("dir"),
                        type=flt.get("type"), state=flt.get("state"), sender=flt.get("sender"), q=flt.get("q"),
                        since_ms=flt.get("since_ms"), until_ms=flt.get("until_ms"), limit=extension.EXPORT_PAGE, before=before))
                page = [r for r in page if p.allows_account(r["account_id"])]
                rows += page
                if len(page) < extension.EXPORT_PAGE:
                    break
                before = (page[-1]["ts_ms"], page[-1]["id"])
            out_path = os.path.join(agent.data_dir, "exports", f"messages-{job_id}.{fmt}")
            return await agent.run_blocking(_export_write, job_id, fmt, rows, out_path)

        agent.spawn_job(job_id, "messages_export", job_body)
        _audit(agent, p, "messages.export", detail={"job_id": job_id, "fmt": fmt})
        return accepted_job(job_id)


def register_downloads(app, agent, P, principal):
    # ================================================================== #52 导出产物
    def _job_result(row: dict[str, Any]) -> dict[str, Any]:
        return json_column(row, "result_json", {}) or {}

    def owned_job(request, job_id):
        """**只许取本人作业的产物**:非 admin 只看自己 `actor` 的行;账号级作业另过 `allow_accounts`。"""
        p = principal(request, "read")
        row = require_found(agent.store.job_get(job_id), "作业不存在:", job_id)
        if row.get("account_id") and not p.allows_account(str(row["account_id"])):
            raise ApiError(403, "FORBIDDEN", "当前令牌无权访问该账号的作业", reason="account_not_allowed")
        if not p.can("admin") and row.get("actor") != p.actor:
            raise ApiError(403, "FORBIDDEN", "只能取本人发起的作业产物", reason="job_not_owned")
        return p, row

    @app.get(f"{P}/exports/{{job_id}}")
    async def get_export(request: Request, job_id: str):
        """#52,级别 R:作业状态 ``{status, rows, bytes, download_url, expires_at}``
        (00 §11.21 [JOB]:本端点 = ``GET /jobs/{job_id}`` 的**别名**,只是形状按 02 #52 逐字给导出视角的键)。"""
        _, row = owned_job(request, job_id)
        res = _job_result(row)
        has_file = bool(res.get("file_path"))
        return {"ok": True, "job_id": job_id, "kind": row["kind"], "status": row["state"],
                "rows": res.get("rows"), "bytes": res.get("bytes"),
                "download_url": f"{P}/exports/{job_id}/file" if (row["state"] == "succeeded" and has_file) else None,
                "expires_at": iso8601(row["expires_ms"]) if row.get("expires_ms") is not None else None}

    @app.get(f"{P}/exports/{{job_id}}/file")
    async def download_export(request: Request, job_id: str):
        """#52 下载(计 1 行):产物字节流。

        🔴 **路径不得穿越**:只认 ``jobs.result_json.file_path``,且必须落在 ``<data_dir>/exports/`` 之内
        (``realpath`` 比对);不接受任何客户端传来的路径片段。
        """
        p, row = owned_job(request, job_id)
        if row["state"] != "succeeded":
            raise ApiError(409, "NOT_APPLICABLE", f"作业尚未成功(当前 {row['state']}),没有产物可下载",
                           reason="job_not_succeeded")
        res = _job_result(row)
        path = res.get("file_path")
        if not isinstance(path, str) or not path:
            raise ApiError(404, "TARGET_NOT_FOUND", "该作业没有产物文件", reason="no_artifact")
        exports_root = os.path.realpath(os.path.join(agent.data_dir, "exports"))
        real = os.path.realpath(path)
        if not (real == exports_root or real.startswith(exports_root + os.sep)):
            jobs_api.log.error("#52 产物路径越界 job=%s path=%s", job_id, path)
            raise ApiError(403, "FORBIDDEN", "产物路径不在导出目录内", reason="path_escape")
        if not os.path.isfile(real):
            raise ApiError(410, "TARGET_NOT_FOUND", "产物已按保留期删除(jobs 随产物 7 天)", reason="expired")
        data = await asyncio.to_thread(lambda: open(real, "rb").read())
        mime = {".jsonl": "application/x-ndjson", ".csv": "text/csv; charset=utf-8", ".zip": "application/zip",
                ".tar": "application/x-tar"}.get(os.path.splitext(real)[1], "application/octet-stream")
        audit_downloads(agent, p, "export.download", detail={"job_id": job_id, "bytes": len(data)})
        return Response(content=data, media_type=mime,
                        headers={"Content-Disposition": f'attachment; filename="{os.path.basename(real)}"'})
