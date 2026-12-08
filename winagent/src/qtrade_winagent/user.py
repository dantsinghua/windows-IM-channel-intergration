"""``user`` —— 用户会话代理 ``qtrade-winagent-user.exe`` 的装配(02 §2.4,C-02)。

计划任务「用户登录时」以**登录用户身份**拉起,**不提权**;需要交互桌面(微信 UI 自动化)与用户自己的 WSL 登记。
它**不监听任何端口**(04 §2.6.3 R-14:防火墙规则里绝不出现会话代理 exe),只作为命名管道的**客户端**被服务调度。

方法名与 ``/wa/v1`` 一一映射(``/wa/v1/wsl/start`` ⇒ ``wsl.start``,02 §2.4.1);混合端点由服务拆好后
只把**管道半**下发过来(如 ``wsl.kernel.apply`` 只带 ``kernel_path`` + ``confirm_shutdown``)。

上线动作(02 §2.1 步 2′):按 ``winagent.toml [wsl] autostart=true`` 拉起发行版 ``qtrade``
(**随用户登录,不随开机**,C-02);失败记日志并由本会话后台每 60s 重试,不阻塞管道心跳。
"""
from __future__ import annotations
import asyncio
import base64
import json
import os
import time
from typing import Any, Callable, Optional

from . import tempvol
from .backends import PipeBackend, PowerBackend, WeChatBackend, WslBackend
from .config import WinAgentConfig
from .errors import BUSY, NOT_READY, WaError
from .logfmt import get_logger
from .pipe import UserAgentLink, _pipe_disconnected
from .wechat import ResourceAttempt, WeChatSession
from .session_lifecycle import SessionLifecycle
from .wslctl import WslCtl

log = get_logger("user")
WSL_RETRY_S = 60.0
WECHAT_MAINTAIN_S = 30.0                  # R6-118:chatlog 回收周期检查(≤ 60 s)


class UserAgent(SessionLifecycle):
    """会话代理主体:把管道方法路由到 ``WslCtl`` / ``WeChatSession`` / ``PowerBackend``。"""

    def __init__(self, cfg: WinAgentConfig, *, pipe: PipeBackend, wsl: WslBackend,
                 wechat: Optional[WeChatBackend] = None, power: Optional[PowerBackend] = None,
                 session_id: str = "1", user_sid: str = "", version: str = "0.1.0", pid: Optional[int] = None,
                 backup_dir: Optional[str] = None, clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 temp_probe: Optional[Callable[[], dict[str, Any]]] = None,
                 session_locked: Optional[Callable[[], Optional[bool]]] = None):
        self.cfg = cfg
        self._clock = clock
        self.wslctl = WslCtl(wsl, cfg.wsl, backup_dir=backup_dir, clock=clock)
        self.wechat = WeChatSession(wechat, cfg.wechat, clock=clock) if wechat is not None else None
        self._power = power
        self._temp_probe = temp_probe or tempvol.sample
        self._session_locked = session_locked
        self._wsl_task: asyncio.Task | None = None
        self._wechat_task: asyncio.Task | None = None
        self._stop_pending = False
        modules = ("wslctl",) + (("wechat",) if (wechat is not None and cfg.wechat.enabled) else ())
        self.link = UserAgentLink(pipe, cfg.ipc, pipe_name=cfg.api.pipe_user, session_id=session_id,
                                  user_sid=user_sid, version=version, pid=pid or os.getpid(), modules=modules,
                                  clock=clock)
        self._cleanup_resources: dict[tuple, dict[str, Any]] = {}
        if self.wechat is not None:
            self.wechat.register_resource = self._register_cleanup_resource
            self.wechat.reserve_resource = self._reserve_cleanup_resource
            self.wechat.complete_resource = self._complete_cleanup_resource
            self.wechat.handoff_cleanup = self._handoff_cleanup
        self._register()

    # ---------------------------------------------------------------- 方法路由
    def _register(self) -> None:
        w = self.wslctl
        self.link.on("wsl.status", lambda p: w.status())
        self.link.on("wsl.network", self._wsl_network)
        self.link.on("wsl.host.update", self._wsl_host_update)
        self.link.on("wsl.start", lambda p: w.start())
        self.link.on("wsl.stop", lambda p: w.stop())
        self.link.on("wsl.restart", lambda p: w.restart(mode=p.get("mode") or "terminate", confirm=bool(p.get("confirm"))))
        for method, handler in (
                ("wsl.version", "_wsl_version"), ("wsl.config.get", "_config_get"), ("wsl.config.put", "_config_put"),
                ("wsl.kernel.verify", "_kernel_verify"), ("wsl.kernel.apply", "_kernel_apply"),
                ("wsl.kernel.rollback", "_kernel_rollback"), ("wsl.distro.repair", "_distro_repair"),
                ("power.display", "_power_display"), ("metrics.deployment-volumes", "_deployment_volumes"),
                ("metrics.temp-volume", "_temp_volume")):
            self.link.on(method, getattr(self, handler))
        self.link.on("wechat.module", self._wechat_module)
        for method, fn in (("wechat.status", self._wechat_status), ("wechat.locate", self._wechat_locate),
                           ("wechat.login.start", self._wechat_login_start),
                           ("wechat.login.cancel", self._wechat_login_cancel),
                           ("wechat.login.status", self._wechat_login_status), ("wechat.bind", self._wechat_bind),
                           ("wechat.logout", self._wechat_logout), ("wechat.key.retry", self._wechat_key_retry),
                           ("wechat.ui-visible", self._wechat_ui_visible), ("wechat.send", self._wechat_send),
                           ("wechat.read", self._wechat_read), ("wechat.media", self._wechat_media),
                           ("wechat.sessions", self._wechat_sessions), ("wechat.screenshot", self._wechat_screenshot),
                           ("wechat.reinstall", self._wechat_reinstall)):
            self.link.on(method, fn)

    async def _maintain_wechat(self) -> None:
        """R6-118:周期检查 chatlog 回收判据(05 §2.4.10);``ensure_server`` 路径发现需回收时提前唤醒。"""
        while self.wechat is not None:
            wx = self.wechat
            await wx.wait_maintain(WECHAT_MAINTAIN_S)
            if not self.cfg.wechat.enabled:
                continue
            try:
                # Cold startup shares the existing maintenance worker, never an IPC deadline.
                if self.link.conn is not None:
                    await wx.ensure_server(check_recycle=False)
                await wx.maintain()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("chatlog 回收检查失败,下个周期重试", extra={
                    "op": "wechat.recycle", "code": getattr(e, "code", "FAILED"),
                    "kv": {"err": type(e).__name__, "reason": getattr(e, "reason", "")}})

    def _warm_wechat(self) -> None:
        """微信后端预热放线程、不等待(全新机器首次导入 pywinauto/comtypes 可达十几秒,别让第一次 #28 撞超时)。"""
        if self.wechat is None:
            return
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, self.wechat.warmup)

    async def _deployment_volumes(self, p: dict[str, Any]) -> dict[str, Any]:
        from .win.storage import probe_deployment_volumes
        try:
            rows = await asyncio.to_thread(probe_deployment_volumes, p, distro=self.cfg.wsl.distro)
        except ValueError as exc:
            raise WaError(NOT_READY, "Deployment volume query unavailable", reason=str(exc), retryable=True) from None
        return {"rows": rows}

    # ---------------------------------------------------------------- wsl
    async def _managed_distro_running(self) -> bool:
        rows = await self.wslctl._wsl.list_distros()
        return any(r.get("name") == self.cfg.wsl.distro and r.get("running") is True for r in rows)

    async def _wsl_network(self, p: dict[str, Any]) -> dict[str, Any]:
        from .netprobe import private_ipv4
        if not await self._managed_distro_running():
            return {"guest_ip": None}
        backend, distro = self.wslctl._wsl, self.cfg.wsl.distro
        mode = await self._wsl_networking_mode()
        if mode == "mirrored":
            return {"networking_mode": "mirrored", "guest_ip": "127.0.0.1"}
        rc, text = await backend.exec(distro, ["ip", "-j", "-4", "route", "show", "default"])
        if rc:
            return {"guest_ip": None}
        try:
            routes = json.loads(text)
            if not isinstance(routes, list) or any(not isinstance(r, dict) for r in routes):
                return {"guest_ip": None}
            devices = {r.get("dev") for r in routes if isinstance(r.get("dev"), str)}
            if len(devices) > 1 or any(not r.get("dev") for r in routes):
                return {"guest_ip": None}
            device = devices.pop() if devices else "eth0"
            rc, text = await backend.exec(distro, ["ip", "-j", "-4", "address", "show", "dev", device,
                                                 "scope", "global"])
            addresses = json.loads(text) if rc == 0 else []
            if not isinstance(addresses, list) or any(not isinstance(row, dict) for row in addresses):
                return {"guest_ip": None}
            rows = [row for row in addresses if row.get("ifname") == device
                    or (routes and "ifname" not in row)]
            if len(rows) != 1:
                return {"guest_ip": None}
            row = rows[0]
            if "ifname" in row:
                flags = row.get("flags", [])
                if (row.get("operstate") not in ("UP", "UNKNOWN") or not isinstance(flags, list)
                        or "UP" not in flags or "LOOPBACK" in flags):
                    return {"guest_ip": None}
            infos = row.get("addr_info", [])
            ips = [private_ipv4(info.get("local")) for info in infos if info.get("family") == "inet"]
            return {"guest_ip": ips[0] if len(ips) == 1 else None}
        except (ValueError, TypeError, AttributeError):
            return {"guest_ip": None}

    async def _wsl_networking_mode(self) -> Optional[str]:
        try:
            rc, output = await self.wslctl._wsl.exec(
                self.cfg.wsl.distro, ["/usr/bin/wslinfo", "--networking-mode"])
            mode = output.strip().lower() if rc == 0 else ""
            return mode if mode in ("nat", "mirrored", "virtioproxy", "none") else None
        except Exception:
            return None

    async def _wsl_host_update(self, p: dict[str, Any]) -> dict[str, Any]:
        from .netprobe import private_ipv4
        if not await self._managed_distro_running():
            return {"written": False}
        host = private_ipv4(p.get("host_ip"))
        if p.get("host_ip") == "127.0.0.1" and await self._wsl_networking_mode() == "mirrored":
            host = "127.0.0.1"
        if not host:
            return {"written": False}
        # Only the fixed public discovery data is accepted; never execute a
        # caller-supplied path or shell fragment. This file contains no secret.
        data = json.dumps({"host_ip": host, "winagent_base_url": f"http://{host}:17610",
                           "wsl_subnet": p.get("wsl_subnet"), "seq": p.get("seq", 0),
                           "written_ms": self._clock()}, separators=(",", ":")).encode()
        script = ("import os,sys,tempfile; p='/run/qtrade'; os.makedirs(p,mode=0o755,exist_ok=True); "
                  "fd,n=tempfile.mkstemp(prefix='.host-',dir=p); os.fchmod(fd,0o644); "
                  "f=os.fdopen(fd,'wb'); f.write(sys.stdin.buffer.read(4096)); f.flush(); "
                  "os.fsync(f.fileno()); f.close(); os.replace(n,p+'/host.json')")
        rc, _ = await self.wslctl._wsl.exec_stdin(
            self.cfg.wsl.distro, ["/opt/qtrade/agent/venv/bin/python", "-c", script], data)
        return {"written": rc == 0}

    async def _wsl_version(self, p: dict[str, Any]) -> Any:
        return await self.wslctl._wsl.version()        # noqa: SLF001 —— WslCtl 拥有后端,这里只读一个版本串

    async def _config_get(self, p: dict[str, Any]) -> Any:
        return self.wslctl.config_get()

    async def _config_put(self, p: dict[str, Any]) -> Any:
        # #25 白名单四键(C-32);安装器/内核流程走 kernel.* 那几个方法,不经本入口
        return self.wslctl.config_put(dict(p.get("desired") or {}),
                                      allow_keys=("memory", "processors", "autoMemoryReclaim", "swap"))

    async def _kernel_verify(self, p: dict[str, Any]) -> Any:
        return (await self.wslctl.kernel_verify()).view()

    async def _kernel_apply(self, p: dict[str, Any]) -> Any:
        if not isinstance(p.get("kernel_path"), str) or not p["kernel_path"].strip():
            raise WaError("INVALID_ARGS", "Kernel apply requires a staged path", reason="kernel_missing", stage="user")
        return await self.wslctl.kernel_write_and_restart(kernel_path=p.get("kernel_path"),
                                                          confirm_shutdown=bool(p.get("confirm_shutdown")))

    async def _kernel_rollback(self, p: dict[str, Any]) -> Any:
        """回滚 = 把 ``kernel=`` 改回备份值(这里以「清空 ``kernel=`` 回默认内核」为基线实现,03 §2.6.5)。"""
        return await self.wslctl.kernel_write_and_restart(kernel_path=p.get("kernel_path"),
                                                          confirm_shutdown=bool(p.get("confirm_shutdown")))

    async def _distro_repair(self, p: dict[str, Any]) -> Any:
        return await self.wslctl.distro_repair(confirm=bool(p.get("confirm")),
                                               rootfs=str(p.get("rootfs") or ""),
                                               backup_tar=str(p.get("backup_tar") or ""))

    # ---------------------------------------------------------------- power(会话代理只负责 ES_DISPLAY_REQUIRED)
    async def _power_display(self, p: dict[str, Any]) -> Any:
        if self._power is None:
            raise WaError(NOT_READY, "会话代理未接电源后端", reason="no_power_backend")
        cur = self._power.current_requests()
        self._power.set_execution_state(system_required=bool(cur.get("system_required")), display_required=bool(p.get("on")))
        return {"applied": True, "display_required": bool(p.get("on"))}

    # ---------------------------------------------------------------- wechat
    def _wx(self) -> WeChatSession:
        if self.wechat is None:
            raise WaError(NOT_READY, "会话代理未加载微信模块", reason="wechat_module_absent")
        return self.wechat

    async def _wechat_module(self, p: dict[str, Any]) -> Any:
        """#43:``enabled`` 改动后服务通知会话代理起/停模块(握手 WELCOME 附带值也走这里)。幂等:同值不动作。"""
        want = bool(p.get("enabled"))
        changed = want != self.cfg.wechat.enabled
        self.cfg = self.cfg.with_wechat(enabled=want)
        if self.wechat is not None:
            self.wechat._cfg = self.cfg.wechat          # noqa: SLF001 —— 配置热更新,唯一写点
            if changed and not want:
                await self.wechat.logout()
            elif want:
                self._warm_wechat()
        return {"enabled": self.cfg.wechat.enabled}

    async def _wechat_status(self, p: dict[str, Any]) -> Any:
        # 2026-10-10 真机:status() 里 psutil 扫进程 / pywinauto 探窗都是阻塞调用,直接跑在事件循环上会把心跳一起卡住;
        # 放到线程里,管道读循环与心跳不受影响(deadline 仍由服务侧 via_pipe 掌握)。
        wx = self._wx()
        if p.get("advance") is True:
            wx.request_server_check()
        out = await wx.read_status(screen_locked=await self._screen_locked())
        # Slow UI probes are shared; their old lock snapshot must not overwrite
        # this request's current session fact after a lock/unlock transition.
        return {**out, "screen_locked": await self._screen_locked()}

    async def _screen_locked(self) -> bool:
        # Only facts from this installing-user process can prove an unlocked desktop.
        try:
            locked = await asyncio.to_thread(self._session_locked) if self._session_locked else None
        except Exception:
            locked = None
        return locked is not False

    async def _wechat_locate(self, p: dict[str, Any]) -> Any:
        """服务侧 #29 version-match 的事实来源(R6-86 承接):``wechat_install`` 没行时按本机实际安装算,不再假定「未安装」。"""
        wx = self._wx()
        return await asyncio.to_thread(wx.locate)

    async def _wechat_login_start(self, p: dict[str, Any]) -> Any:
        # main_wnd_class:R6-58 (at) ②——服务侧按 account_id 算好的「该 wxid 行值 / 配置默认」,这里只应用
        return await self._wx().login_start(account_id=p.get("account_id"), login_session_id=p.get("login_session_id"),
                                            main_wnd_class=p.get("main_wnd_class"),
                                            supported_versions=tuple(p.get("supported_versions") or ()))

    async def _wechat_login_cancel(self, p: dict[str, Any]) -> Any:
        wx = self._wx()
        out = await wx.login_cancel(login_session_id=p.get("login_session_id"))
        if out.get("cancelled") and out.get("cleanup_pending"):
            out["handoff_acked"] = await self._handoff_cleanup(out["login_session_id"], action="cancel")
        return self._with_narrator_target(wx, out)

    async def _wechat_login_status(self, p: dict[str, Any]) -> Any:
        wx = self._wx()
        out = await wx.poll() if p.get("advance") is True else wx.login_status()
        if p.get("advance") is True and (out.get("narrator") or {}).get("stop_pending"):
            await self._handoff_cleanup(out.get("login_session_id", ""), action="cancel")
        return self._with_narrator_target(wx, out)

    @staticmethod
    def _with_narrator_target(wx: WeChatSession, out: dict[str, Any]) -> dict[str, Any]:
        s = wx.session
        if s is not None and s.narrator_owned and out.get("login_session_id") == s.login_session_id:
            out["_narrator_target"] = dict(s.narrator_target) if s.narrator_target else None
        return out

    async def _wechat_bind(self, p: dict[str, Any]) -> Any:
        wx = self._wx()
        s = wx.session
        if s is not None:
            s.wxid = p.get("wxid") or s.wxid
            s.account_id = p.get("account_id") or s.account_id
        # main_wnd_class:R6-58 (at) ①——把这次探测到的主窗口类名随响应带回,服务侧据此 record_main_wnd_class
        # (方向仍是「服务发请求、结果随响应带回」,本类自己不碰 DB)
        return {"ok": True, "wxid": p.get("wxid"), "account_id": p.get("account_id"),
                "main_wnd_class": wx.detected_main_wnd_class()}

    async def _wechat_logout(self, p: dict[str, Any]) -> Any:
        return await self._wx().logout()

    async def _wechat_key_retry(self, p: dict[str, Any]) -> Any:
        return await self._wx().key_retry()

    async def _wechat_ui_visible(self, p: dict[str, Any]) -> Any:
        return self._wx().ui_visible()

    async def _wechat_send(self, p: dict[str, Any]) -> Any:
        return await self._wx().send(session_name=str(p.get("session_name") or ""), text=p.get("text"),
                                     image_path=p.get("image_path"), idempotency_key=p.get("idempotency_key"),
                                     confirm_timeout_ms=p.get("confirm_timeout_ms"))

    async def _wechat_read(self, p: dict[str, Any]) -> Any:
        return await self._wx().read(talker=p.get("talker"), since_seq=p.get("since_seq"), limit=p.get("limit"))

    @staticmethod
    def _sniff_image_mime(raw: bytes) -> str:
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if raw.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if raw.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return "image/webp"
        if raw.startswith(b"BM"):
            return "image/bmp"
        return "image/jpeg"

    async def _wechat_media(self, p: dict[str, Any]) -> Any:
        """截图/媒体走 base64 装进一帧;单帧 ≤ ``[ipc] max_frame_kb``(02 §2.4.1),超限由 ``FakePipeConn``/真管道拒。"""
        raw, quality = await self._wx().media_resource(str(p.get("key") or ""))
        return {"b64": base64.b64encode(raw).decode("ascii"),
                "content_type": self._sniff_image_mime(raw), "quality": quality}

    async def _wechat_sessions(self, p: dict[str, Any]) -> Any:
        return {"sessions": await self._wx().sessions(keyword=p.get("keyword"), limit=int(p.get("limit") or 100))}

    async def _wechat_screenshot(self, p: dict[str, Any]) -> Any:
        raw = await self._wx().screenshot(screen_locked=await self._screen_locked())
        return {"b64": base64.b64encode(raw).decode("ascii"), "content_type": "image/png"}

    async def _wechat_reinstall(self, p: dict[str, Any]) -> Any:
        return await self._wx().reinstall(installer=p.get("installer"))
