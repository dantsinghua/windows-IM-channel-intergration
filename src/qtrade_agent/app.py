"""Agent 进程装配(02 §2.1 启动顺序 / §2.6 崩溃恢复与启动恢复)。

启动:打开 agent.db → 迁移 → 崩溃恢复(queued/running 指令改 failed、SENDING 幂等行改 ABANDONED)→ 装配
events/alerts/health/pool/runtime/vault/winagent/adapters(企点 + QQ + 微信)/bus/accounts/mail/webhook/maintenance/
pool 校准/workflow/HMAC → 注册 scheduler 任务 → 启动恢复(02 §2.6:按 desired_state 串行 start)→ api 开始监听。
真机后端(``DockerCliBackend``/``AdbCliBackend``/``WinAgentVault``/``WebsocketsTransport``/``UrllibHttp``/
``ImapLibBackend`` 等)只在没注入假实现时才用;开发容器里一律注入 ``runtime.FakeContainers``/``FakeAdb``/
``FakeVault``/``FakeWinAgent``/``FakeOneBot``/``FakeWeChatWinAgent``/``FakeHttp``/``FakeImap`` 等,缺省不连任何真服务
(``[mail] enabled=false``、``webhooks`` 表空、``adapters`` 只在账号 start 时才建连)。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Optional
from .adapters.base import Account
from .adapters.qidian.maindb import AdbMainDb, LocalSqliteMainDb, MainDb
from .runtime import DockerCliBackend

from .app_lifecycle import AgentLifecycle, _app_lock
from .app_reporting import ReportingProviders, session_contacts
from .app_wiring import AgentServices
from .mail.service import ApplicationDelivery
from .health import AgentHealthChecks
from .scheduler import ApplicationJobs, daily_at, register_application_tasks
from .scheduler import (CALIB_TICK_S, DAILY_TICK_S, DISK_TICK_S, H02_INTERVAL_S, H03_INTERVAL_S,
                        MAIL_CONFIRM_TICK_S, MAIL_SECRET_MIGRATE_S, MAIL_SEND_TICK_S, WEBHOOK_TICK_S)

log = logging.getLogger("qtrade.app")


async def _sender_not_wired(acct: Account, native_id: str, text: str) -> bool:
    """默认执行层:真机 RPA 尚未接入 ⇒ 点不了发送键。返回 False → SEND_FAILED(retryable)。"""
    log.error("企点 UI 执行层未接入(account=%s),send 无法执行", acct.id)
    return False


class AgentApp(AgentServices, AgentLifecycle, ApplicationJobs, AgentHealthChecks, ApplicationDelivery, ReportingProviders):
    def open(self) -> "AgentApp":
        self.store.open()
        if n := self.store.abandon_inflight(self.clock()):       # §2.6 崩溃恢复
            log.warning("崩溃恢复:%d 条悬挂指令改 failed", n)
        adb_backend = self._wire_runtime(DockerCliBackend)
        self._wire_accounts(adb_backend, _sender_not_wired)
        self._wire_services()
        register_application_tasks(self)
        self._initialize_reporting()
        return self

    async def _wa_media_resource(self, path: str) -> tuple[bytes, Optional[str]]:
        """真下载器取微信 chatlog 图片及质量头(``X-WeChat-Image-Quality: original|hd``)。"""
        from .media import MediaFetchError, winagent_media_error
        from .winagent_client import WinAgentUnavailable
        try:
            status, headers, raw = await self.winagent.request("GET", path, timeout_s=30.0, raw=True)
        except (WinAgentUnavailable, OSError, TimeoutError):
            raise MediaFetchError("winagent_unreachable", retryable=True) from None
        if status != 200:
            raise winagent_media_error(status, raw)
        quality = None
        if isinstance(headers, dict):
            for k, v in headers.items():
                if isinstance(k, str) and k.lower() == "x-wechat-image-quality" and v in ("original", "hd"):
                    quality = v
                    break
        return raw, quality

    async def _wa_media_raw(self, path: str) -> bytes:
        """真下载器取微信 chatlog 图片的出口(#40 ``GET /wa/v1/wechat/media/<md5>``,二进制)。"""
        raw, _ = await self._wa_media_resource(path)
        return raw

    def _wechat_screenshot_media(self, acct: Account, png: bytes) -> dict[str, Any]:
        """微信截图落 ``media/``(02 §2.8.2),只把引用给回 ``CommandResult.data``。"""
        try:
            out = self.media.put_bytes(png, kind="image", origin={"kind": "wechat_screenshot", "account_id": acct.id})
        except Exception as e:                       # 落盘失败不影响截图本身(字节仍在 data.png 里)
            log.warning("微信截图落 media 失败 account=%s: %s", acct.id, e)
            return {}
        return {k: out[k] for k in ("media_id", "sha256") if out.get(k) is not None}

    async def media_tick(self) -> None:
        """02 §2.8.2:把 ``messages.media_json`` 里新出现的引用建成 ``media`` 行,再把 ``policy=eager`` 的下下来。

        ``lazy``(``file``/``video``)只建行、等 #96 触发;磁盘 high 水位起整轮不下载(``maintenance`` 的开关)。
        """
        await self.run_blocking(self.media.scan_messages)
        await self.media.fetch_eager()

    # ------------------------------------------------------------------ 装配期小工具
    @property
    def data_dir(self) -> str:
        """02 §4 固定目录根(``media/``、``cores/``、``mail/archive/``、``accounts/<id>/raw/`` 都在它下面)。
        缺省取 ``agent.db`` 所在目录 —— 开发容器里那就是 tmp,不会去碰 ``/var/lib/qtrade``。"""
        if self._data_dir:
            return self._data_dir
        return os.getcwd() if self.store.path == ":memory:" else os.path.dirname(os.path.abspath(self.store.path))

    def _maindb_for_uid(self, self_uid: str, acct: Account) -> MainDb:
        row = self.store.get_account_full(acct.id)
        if (acct.channel != "qidian" or not self_uid
                or acct.self_uid and acct.self_uid != self_uid
                or row and row.get("self_uid") and row["self_uid"] != self_uid):
            raise ValueError("Capture UID conflicts with the explicit account")
        if self._maindb_factory is not None:
            return self._maindb_factory(self_uid, acct)
        serial = acct.extra.get("adb_serial")
        if serial:
            return AdbMainDb(serial, self_uid)
        return LocalSqliteMainDb(f"/data/data/com.tencent.qidian/databases/{self_uid}.db")


    # ------------------------------------------------------------------ 异步作业(00 §11.21 [JOB] 统一契约)
    async def export_identity_job_body(self, job_id: str, account_id: str) -> dict[str, Any]:
        """#99 **仅 QQ**:把 ``accounts/<id>/data``(qq_data 卷)打成 tar,产物路径进 ``jobs.result_json``。

        账号已在 ``stopped``(端点前置判过),直接打包宿主目录;经 ``GET /exports/{job_id}/file`` 下载。
        """
        import tarfile
        src = self.runtime.data_dir(account_id)
        out_dir = os.path.join(self.data_dir, "exports")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{account_id}-qq_data-{job_id}.tar")

        def pack() -> int:
            with tarfile.open(path, "w") as tf:
                tf.add(src, arcname=f"{account_id}/data")
            return os.path.getsize(path)

        size = await self.run_blocking(pack)
        self.store.insert_audit(kind="system", transport="system", actor="system:export", action="account.export_identity",
                                account_id=account_id, result_code="OK", detail={"job_id": job_id, "bytes": size},
                                now_ms=self.clock())
        return {"file_path": path, "bytes": size, "account_id": account_id}

    async def reconnect_adb(self, row: dict[str, Any]) -> dict[str, Any]:
        """#100 / 04 H06 自愈同一实现:``adb disconnect`` + ``connect``;回真实的 ``adb_state``。"""
        serial = row.get("adb_serial") or f"127.0.0.1:{16000 + int(row['seq'])}"
        await self.runtime._adb.disconnect(serial)
        ok = await self.runtime._adb.connect(serial)
        if ok:
            await self.runtime.ensure_root(row)                     # R6-28:reconnect 成功后复提权
        devices = await self.runtime._adb.devices()
        return {"serial": serial, "reconnected": bool(ok), "adb_state": devices.get(serial) or "missing"}

    async def restart_stream(self, row: dict[str, Any]) -> dict[str, Any]:
        """#101 / 04 H07 自愈同一实现:重建 ``adb forward`` 与 scrcpy-server。

        画面流执行体(``screen_scrcpy.ScrcpyBackend``)装配了 ⇒ 交给它:有在跑的流就真重拉、已连 WS 收
        ``{type:'restart'}``;没人在看只重建 forward、``stream_restarted:false``。
        没装配 ⇒ 只重建 ``adb forward``,如实回 ``stream_restarted:false``(rulings R6-58 (cw))。
        """
        serial = row.get("adb_serial") or f"127.0.0.1:{16000 + int(row['seq'])}"
        port = row.get("stream_port") or (16500 + int(row["seq"]))
        restart = getattr(getattr(self, "stream_backend", None), "restart", None)
        if restart is not None:
            try:
                res = await restart(row["id"])
            except Exception as e:
                log.warning("#101 重建画面流失败 account=%s: %s", row["id"], e)
                res = {"forward_rebuilt": False, "stream_restarted": False}
            return {"serial": serial, "stream_port": port, "forward_rebuilt": bool(res.get("forward_rebuilt")),
                    "stream_restarted": bool(res.get("stream_restarted"))}
        forwarded = False
        fn = getattr(self.runtime._adb, "forward", None)
        if fn is not None:
            try:
                await fn(serial, f"tcp:{port}", "localabstract:scrcpy")
                forwarded = True
            except Exception as e:
                log.warning("#101 重建 adb forward 失败 account=%s: %s", row["id"], e)
        return {"serial": serial, "stream_port": port, "forward_rebuilt": forwarded, "stream_restarted": False}

    async def on_host_resume(self, resume_ms: int) -> None:
        """04 §2.10 唤醒后:全部企点账号 adb 探活一轮,reconnect 成功后复跑 ``ensure_root``(R6-28;宽限窗 R6-32)。"""
        log.info("主机唤醒(last_resume_ms=%d):企点账号 adb 重连 + ensure_root", resume_ms)
        for row in self.store.list_accounts(channel="qidian", state="running"):
            try:
                await self.runtime._adb.disconnect(f"127.0.0.1:{16000 + int(row['seq'])}")
                await self.runtime._adb.connect(f"127.0.0.1:{16000 + int(row['seq'])}")
                await self.runtime.ensure_root(row)
            except Exception as e:
                log.warning("唤醒后 %s 重连/提权失败: %s", row["id"], e)

    def _xunjia_v22_contacts(self, row):
        if row.get("channel") == "wechat":
            return {"contacts": self._xunjia_institution_friends(row), "org_state": "unreported"}
        from .adapters.qidian.contacts import list_private_contacts
        # 界面定位表降级时，组织只读路径仍须核验实际账号、设备和数据源。
        ui_fallback = row.get("state") == "degraded" and row.get("state_code") == "UI_UNEXPECTED"
        if not row.get("self_uid") or (row.get("state") != "running" and not ui_fallback):
            raise RuntimeError("collector_contacts_account_not_running")
        identity = self._xunjia_org_source_identity(row)
        account = Account(id=row["id"], channel="qidian", state=row["state"], self_uid=row["self_uid"],
            extra={"adb_serial": identity[2] if identity else row.get("adb_serial") or f"127.0.0.1:{16000 + int(row['seq'])}"})
        source = self._maindb_for_uid(str(row["self_uid"]), account)
        if all(hasattr(source, key) for key in ("adb", "serial", "server_port", "_shell")):
            from .adapters.qidian.org import OrgReadError
            if identity is None:
                raise OrgReadError("ORG_NATIVE_IDENTITY_UNVERIFIED")
            if source.serial != identity[2] or str(source.path) != f"/data/data/com.tencent.qidian/databases/{identity[1]}.db":
                raise OrgReadError("ORG_ACCOUNT_SOURCE_CHANGED")
            def current_identity():
                current = self._xunjia_org_source_identity(row)
                if current != identity:
                    raise OrgReadError("ORG_ACCOUNT_SOURCE_CHANGED")
                return current
            source.org_source_identity = identity
            source.org_identity_check = current_identity
        if not source.exists():
            raise RuntimeError("collector_contacts_source_unavailable")
        contacts = list_private_contacts(source.list_contact_source_rows())
        from .adapters.qidian.org import OrgReadError, read_account_org
        if not hasattr(self, "_xunjia_org_cache"):
            self._xunjia_org_cache = {}
        try:
            organization = read_account_org(source, str(row["self_uid"]),
                self._xunjia_org_config(str(row["self_uid"])), cache=self._xunjia_org_cache)
        except OrgReadError as exc:
            organization = {"org_state": exc.state, "org_error": exc.code}
        return {"contacts": contacts, **organization}

    def _xunjia_institution_friends(self, row):
        if row.get("channel") == "wechat":
            # Existing WinAgent read endpoint; never starts or logs in an account.
            future = asyncio.run_coroutine_threadsafe(self._xunjia_wechat_directory(row), self.xunjia_v22_host.loop)
            sessions = future.result(timeout=30)
            return session_contacts(sessions, "文件传输助手")
        from .adapters.qidian.contacts import list_private_contacts
        if row.get("state") not in ("running","degraded") or not row.get("self_uid"):
            raise RuntimeError("collector_contacts_account_not_running")
        account=Account(id=row["id"],channel="qidian",state=row["state"],self_uid=row["self_uid"],
            extra={"adb_serial":row.get("adb_serial") or f"127.0.0.1:{16000+int(row['seq'])}"})
        source=self._maindb_for_uid(str(row["self_uid"]),account)
        if not source.exists():raise RuntimeError("collector_contacts_source_unavailable")
        return list_private_contacts(source.list_contact_source_rows())

    async def _capture_wechat_media_refresh(self, grant, native_id, ext_msg_id):
        """Refresh one explicitly granted historical media reference without moving a cursor."""
        from .adapters.wechat.normalize import to_message
        from relay.protocol import ProtocolError
        capture = getattr(self.xunjia_v22_host, "capture", None)
        if capture is None or not capture.authorized(grant) or native_id not in grant.selected_native_ids:
            raise ProtocolError("CAPTURE_BACKFILL_NOT_AUTHORIZED")
        prefix = native_id + ":"
        if not isinstance(ext_msg_id, str) or not ext_msg_id.startswith(prefix) or not ext_msg_id[len(prefix):].isdigit():
            raise ProtocolError("CAPTURE_BACKFILL_NATIVE_ID_INVALID")
        seq = int(ext_msg_id[len(prefix):])
        if not 0 < seq < 2**63:
            raise ProtocolError("CAPTURE_BACKFILL_NATIVE_ID_INVALID")
        rows = [row for row in self.store.list_accounts(channel="wechat")
                if row.get("self_uid") == grant.account_uid and row.get("enabled", True)
                and not row.get("deleted_ms") and row.get("state") in ("running", "degraded")]
        if len(rows) != 1:
            raise ProtocolError("CAPTURE_NATIVE_ACCOUNT_AMBIGUOUS")
        account = rows[0]
        identity = self.store.native_identity(account["id"])
        stored = self.store.con.execute("SELECT id FROM messages WHERE account_id=? AND session_id=? AND ext_msg_id=?",
                    (account["id"], account["id"]+":"+native_id, ext_msg_id)).fetchall()
        if len(stored) != 1:
            raise ProtocolError("CAPTURE_BACKFILL_NATIVE_AMBIGUOUS")
        existing = self.store.get_message(stored[0]["id"])
        if not existing or existing["type"] != "image" or existing.get("source") != "chatlog":
            raise ProtocolError("CAPTURE_BACKFILL_IMAGE_REQUIRED")
        for before in (True, False):
            presence = await self._xunjia_institution_presence(account)
            current = self.store.get_account(account["id"])
            if (presence.get("state") != "online" or presence.get("self_uid") != grant.account_uid
                    or not current or not current.get("enabled", True) or current.get("self_uid") != grant.account_uid
                    or current.get("state") not in ("running", "degraded")
                    or self.store.native_identity(account["id"]) != identity or not capture.authorized(grant)):
                raise ProtocolError("CAPTURE_BACKFILL_IDENTITY_CHANGED")
            if before:
                native_rows = await self.wechat_client.read(talker=native_id, since_seq=seq-1, limit=2)
        matching = [row for row in native_rows if row.get("talker") == native_id and row.get("seq") == seq]
        if len(matching) != 1:
            raise ProtocolError("CAPTURE_BACKFILL_NATIVE_AMBIGUOUS")
        message = to_message(account["id"], matching[0], self_uid=grant.account_uid,
                             self_nick=account.get("self_nick"))
        if (message.ext_msg_id != ext_msg_id or message.type != existing["type"]
                or message.dir != existing["dir"] or message.ts_ms != existing["ts_ms"] or not message.media):
            raise ProtocolError("CAPTURE_BACKFILL_NATIVE_MISMATCH")
        # A completed ready original/HD media reference is retained; if media_json is
        # non-empty but linked media rows are still pending/failed or stuck at thumb,
        # re-fetch them explicitly so operator backfill can recover delayed originals.
        existing_items = json.loads(existing["media_json"] or "[]")
        if existing_items:
            repaired = False
            media_svc = getattr(self, "media", None)
            if media_svc is not None:
                if any(isinstance(item, dict) and item.get("media_id") is None for item in existing_items):
                    media_svc.scan_messages()
                    refreshed_row = self.store.get_message(existing["id"])
                    existing_items = json.loads((refreshed_row or existing)["media_json"] or "[]")
                for item in existing_items:
                    mid = item.get("media_id") if isinstance(item, dict) else None
                    if type(mid) is not int:
                        continue
                    stored_media = media_svc.get(mid)
                    origin_q = None
                    if stored_media and stored_media.get("origin_json"):
                        try:
                            origin_q = json.loads(stored_media["origin_json"]).get("quality")
                        except (TypeError, ValueError, AttributeError):
                            origin_q = None
                    if stored_media is None or stored_media.get("status") != "ready" or origin_q == "thumb" or item.get("quality") == "thumb":
                        with self.store._tx() as conn:
                            conn.execute("UPDATE media SET status='pending',attempts=0,next_attempt_ms=NULL,fail_reason=NULL "
                                         "WHERE id=? AND status<>'ready'", (mid,))
                        outcome = await media_svc.fetch_into(mid)
                        if outcome.get("status") == "ready":
                            repaired = True
                presence = await self._xunjia_institution_presence(account)
                current = self.store.get_account(account["id"])
                if (presence.get("state") != "online" or presence.get("self_uid") != grant.account_uid
                        or not current or not current.get("enabled", True) or current.get("self_uid") != grant.account_uid
                        or current.get("state") not in ("running", "degraded")
                        or self.store.native_identity(account["id"]) != identity or not capture.authorized(grant)):
                    raise ProtocolError("CAPTURE_BACKFILL_IDENTITY_CHANGED")
            self.store.register_capture_source(existing["id"], account_id=account["id"], expected_uid=grant.account_uid,
                expected_epoch=identity.get("epoch", 0), expected_ext=ext_msg_id)
            return repaired
        changed = self.store.complete_native_media(existing["id"], account_id=account["id"],
            expected_uid=grant.account_uid, expected_epoch=identity.get("epoch", 0),
            expected_ext=ext_msg_id, media=message.media, expected_media_json=existing["media_json"])
        if changed and getattr(self, "media", None) is not None:
            self.media.scan_messages()
            refreshed_row = self.store.get_message(existing["id"])
            for item in json.loads((refreshed_row or {}).get("media_json") or "[]"):
                mid = item.get("media_id") if isinstance(item, dict) else None
                if type(mid) is int:
                    await self.media.fetch_into(mid)
        self.store.register_capture_source(existing["id"], account_id=account["id"], expected_uid=grant.account_uid,
            expected_epoch=identity.get("epoch", 0), expected_ext=ext_msg_id)
        return changed

    def _capture_wechat_media_refresher(self, grant, native_id, ext_msg_id):
        future = asyncio.run_coroutine_threadsafe(
            self._capture_wechat_media_refresh(grant, native_id, ext_msg_id), self.xunjia_v22_host.loop)
        try:
            return future.result(timeout=30)
        except TimeoutError:
            future.cancel()
            raise

    # ------------------------------------------------------------------ 生命周期
    async def _close_integrations(self):
        await self._stop_quietly(self.webhooks.stop(), "webhook 投递器")
        for run_id, t in list(getattr(self.workflows, "tasks", {}).items()):
            t.cancel()
            await self._await_quietly(t, f"workflow run {run_id}")
        if getattr(self, "bus", None) is not None:
            self._stop_pending = [{"owner": "bus", "kind": "execution", "identity": "bus"}]
            await self.bus.wait_quiescent()
        if (qq := self.adapters.get("qq")) is not None:
            self._stop_pending = [{"owner": "qq", "kind": "close", "identity": "onebot-sessions"}]
            await self._retry_close(qq.close, owner="qq", code="QQ_SESSIONS_CLOSE_FAILED")
        self._stop_phase = "CLOSING"
        self._stop_pending = [{"owner": "app", "kind": "close", "identity": "adapters-store"}]
        if getattr(self, "bus", None) is not None:
            await self.bus.close()
        wa = self.adapters.get("wechat")
        if wa is not None:
            for row in self.store.list_accounts(channel="wechat"):
                await self._stop_quietly(wa.stop(self._wechat_account(row), graceful=True), f"微信读循环 {row['id']}")
        sb = getattr(self, "stream_backend", None)
        if sb is not None and hasattr(sb, "aclose"):
            await self._stop_quietly(sb.aclose(), "画面流(scrcpy-server)")
        self.store.close()
        self._stop_pending = []
        self._stop_phase = "STOPPED"

    @staticmethod
    async def _stop_quietly(coro, what: str) -> None:
        try:
            await coro
        except Exception as e:                    # 收尾的任一步失败都不许挡住后面的收尾
            log.warning("停止 %s 时出错: %s", what, e)

    @staticmethod
    async def _await_quietly(task, what: str) -> None:
        try:
            await task
        except (asyncio.CancelledError, Exception) as e:
            log.debug("收尾 %s: %r", what, e)

    def create_api(self):
        from .api.app import create_api
        return create_api(self)
