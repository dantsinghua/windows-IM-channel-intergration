from __future__ import annotations
from typing import Any


class SessionLifecycle:
    # ---------------------------------------------------------------- 生命周期
    async def start(self) -> dict[str, Any]:
        from . import user
        welcome = await self.link.connect()
        # R6-88:微信模块开关以服务侧(C-43 真值 toml 的持有者)为准 —— 本进程启动时读到的 toml 可能已过时
        # (用户登录桌面前控制台已启用过模块 / 服务与会话代理任一方重启过);握手即对齐,后续 `wechat.module` 推送再变更。
        if isinstance(welcome, dict) and "wechat_enabled" in welcome:
            await self._wechat_module({"enabled": bool(welcome["wechat_enabled"])})
        if self._wsl_task is None:
            self._wsl_task = user.asyncio.create_task(self._maintain_wsl(), name="ua-wsl-lifecycle")
        if self.wechat is not None and self._wechat_task is None:
            self._wechat_task = user.asyncio.create_task(self._maintain_wechat(), name="ua-wechat-maintain")
        if self.cfg.wechat.enabled:
            self._warm_wechat()
        return welcome

    async def _maintain_wsl(self) -> None:
        from . import user
        while True:
            try:
                await self.wslctl.ensure_running()
            except Exception as e:
                detail = str(e)
                if len(detail) > 4096:
                    marker = "...[truncated]..."
                    detail = detail[:512] + marker + detail[-(4096 - 512 - len(marker)):]
                user.log.warning("发行版启动或持有失败,60s 后重试", extra={"op": "wsl.start", "code": "FAILED",
                                                            "kv": {"err": type(e).__name__,
                                                                   "detail": detail}})
            await user.asyncio.sleep(user.WSL_RETRY_S)

    async def _temp_volume(self, p: dict[str, Any]) -> dict[str, Any]:
        """R6-118 T4:本会话代理(chatlog 继承同一环境)的 ``%TEMP%`` 所在卷空闲量,交服务产生 ``WINAGENT_TEMP_DISK_LOW``。"""
        from . import user
        try:
            out = await user.asyncio.to_thread(self._temp_probe)
        except OSError:
            raise user.WaError(user.NOT_READY, "Temporary directory volume unavailable", reason="temp_volume_unavailable",
                          retryable=True) from None
        return {"volume": out.get("volume"), "free_bytes": out.get("free_bytes")}

    async def run(self) -> None:
        from . import user
        connection = self.link.conn
        if connection is None:
            return
        try:
            await self.link.run()
        except Exception as e:
            if not user._pipe_disconnected(e):
                raise
            user.log.warning("服务管道断开,等待重连", extra={"op": "pipe.run", "code": "DISCONNECTED",
                                                      "kv": {"err": type(e).__name__}})
        finally:
            try:
                # 暂时断线只收口旧管道请求,不释放发行版持有者或覆盖运行意图。
                await self.link.stop(expected_connection=connection)
            except Exception as e:
                if not user._pipe_disconnected(e):
                    raise

    async def _reserve_cleanup_resource(self, session, kind, generation):
        from . import user
        from .cleanup import CAPABILITY
        if CAPABILITY not in (self.link.welcome or {}).get("capabilities", []):
            return
        key = (session.login_session_id, kind, generation)
        params = {"protocol_version": 1, "attempt_id": session.login_session_id,
                  "account_id": session.account_id, "kind": kind, "generation": generation,
                  "target": None}
        if isinstance(session, user.ResourceAttempt):
            params["resource_scope"] = "selfheal"
        resource = self._cleanup_resources.setdefault(key, {"params": params, "ticket": None, "reservation": None})
        try:
            ack = await self.link.control_call("wechat.cleanup.register", {**params, "phase": "reserve"}, timeout_s=5)
        except user.WaError as exc:
            if exc.reason == "cleanup_capacity":
                self._cleanup_resources.pop(key, None)  # Explicit rejection acquired nothing.
            raise
        resource["reservation"] = ack
        if ack.get("state") != "RESERVED":
            raise user.WaError(user.BUSY, "Cleanup reservation already bound or closed", reason="cleanup_reservation_closed")
        # From this return onward native acquisition may have started. A missing
        # result is not proof that no process was created.
        resource["acquire_started"] = True

    async def _bind_cleanup_resource(self, resource):
        params = dict(resource["params"])
        reservation = resource.get("reservation")
        if reservation is not None:
            params.update(phase="bind", reservation_id=reservation["ticket_id"], revision=reservation["revision"])
        resource["ticket"] = await self.link.control_call("wechat.cleanup.register", params, timeout_s=5)

    async def _bound_cleanup_ticket(self, resource):
        if resource["ticket"] is None:
            await self._bind_cleanup_resource(resource)
        return resource["ticket"]

    async def _register_cleanup_resource(self, session, kind, generation, target):
        from .cleanup import CAPABILITY
        if CAPABILITY not in (self.link.welcome or {}).get("capabilities", []):
            return
        key = (session.login_session_id, kind, generation)
        resource = self._cleanup_resources[key]
        resource["params"]["target"] = dict(target)
        await self._bind_cleanup_resource(resource)

    async def _complete_cleanup_resource(self, session, kind, generation) -> bool:
        from . import user
        key = (session.login_session_id, kind, generation)
        resource = self._cleanup_resources.get(key)
        if resource is None:
            return True
        try:
            no_target = resource["params"]["target"] is None
            if no_target:
                if resource.get("acquire_started"):
                    return False
                if resource.get("reservation") is None:
                    resource["reservation"] = await self.link.control_call("wechat.cleanup.register",
                        {**resource["params"], "phase": "reserve"}, timeout_s=5)
                ticket = resource["reservation"]
            else:
                ticket = await self._bound_cleanup_ticket(resource)
            ack = await self.link.control_call("wechat.cleanup.cancel", {
                "ticket_id": ticket["ticket_id"], "revision": ticket["revision"],
                "local_complete": True, "acquire_closed": no_target}, timeout_s=5)
            if ack.get("ticket_id") == ticket["ticket_id"] and ack.get("state") == "DONE":
                self._cleanup_resources.pop(key, None)
                return True
            if not no_target:
                resource["ticket"] = ack
        except Exception:
            user.log.exception("Local cleanup receipt unconfirmed")
        return False

    async def _handoff_cleanup(self, attempt: str, *, action: str = "handoff") -> bool:
        from . import user
        from .cleanup import CAPABILITY
        if CAPABILITY not in (self.link.welcome or {}).get("capabilities", []) or self.link.conn is None:
            return False
        resources = [r for r in self._cleanup_resources.values() if r["params"]["attempt_id"] == attempt]
        if not resources:
            return False
        accepted = True
        for resource in resources:
            try:
                ticket = await self._bound_cleanup_ticket(resource)
                ack = await self.link.control_call("wechat.cleanup." + action,
                    {"ticket_id": ticket["ticket_id"], "revision": ticket["revision"]}, timeout_s=5)
                if ack.get("ticket_id") != ticket["ticket_id"] or ack.get("state") not in (
                        "PENDING", "RUNNING", "DONE", "NEEDS_REVIEW"):
                    accepted = False
                else:
                    resource["ticket"] = ack
            except Exception:
                accepted = False
                user.log.exception("Cleanup handoff unacknowledged")
        return accepted

    async def stop(self) -> dict[str, Any]:
        from . import user
        maintain = getattr(self, "_wechat_task", None)
        if maintain is not None:
            maintain.cancel()
            await user.asyncio.gather(maintain, return_exceptions=True)
            self._wechat_task = None
        pending = False
        if self.wechat is not None:
            await self.wechat.close()
            snapshot = self.wechat.cleanup_status()
            resources = getattr(self, "_cleanup_resources", {})
            attempts = set(snapshot["attempt_ids"]) | {r["params"]["attempt_id"] for r in resources.values()}
            pending = snapshot["cleanup_pending"] or bool(resources)
            if pending:
                accepted = bool(attempts) and not snapshot["untracked_pending"]
                for attempt in sorted(attempts):
                    acked = await self._handoff_cleanup(attempt)
                    accepted = accepted and acked
                if not accepted:
                    self._stop_pending = True
                    return {"cleanup_pending": True, "handoff_acked": False}
        self._stop_pending = False
        try:
            await self.link.stop()
        finally:
            if self._wsl_task is not None:
                self._wsl_task.cancel()
                await user.asyncio.gather(self._wsl_task, return_exceptions=True)
                self._wsl_task = None
            await self.wslctl.close()
        return {"cleanup_pending": pending, "handoff_acked": pending}
