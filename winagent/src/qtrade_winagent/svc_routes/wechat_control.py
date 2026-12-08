from __future__ import annotations
import asyncio
from typing import Any, Optional

from fastapi import FastAPI, Request, Response

from .. import alerts as A, svc
from ..errors import INTERNAL, INVALID_ARGS, WaError
from ..svc import (
    ROLE_AGENT, ROLE_CONSOLE, ROLE_INSTALLER, TIMEOUT_S, accepted, authorized, fail, log,
    wa_response,
)


def register(app: FastAPI, d: svc.SvcDeps, auth, via_pipe, call_user) -> None:
    # ================================================================== #28~#43 wechat
    def _wechat_enabled_guard() -> None:
        if not d.cfg.wechat.enabled:
            raise WaError("NOT_READY", "微信模块未启用(winagent.toml [wechat] enabled=false)", reason="wechat_disabled")

    @app.get("/wa/v1/wechat/status")
    async def wechat_status(request: Request):                                    # type: ignore[no-untyped-def]
        try:
            role = auth(request, (ROLE_AGENT, ROLE_CONSOLE), action="wechat.status")
            if not d.cfg.wechat.enabled:
                return {"enabled": False, "wechat": None, "chatlog": None, "ritual_done": None,
                        "screen_locked": None, "login_session": None, "hosts_block": d.hosts_block.state()}
            advance = role == ROLE_AGENT
            out = await via_pipe("wechat.status", {"advance": advance},
                                 timeout_s=TIMEOUT_S["wechat_read" if advance else "wechat_snapshot"], request=request)
        except WaError as e:
            return fail(e, request)
        out["hosts_block"] = d.hosts_block.state()                                 # #33b:状态并入 #28
        return out

    @app.get("/wa/v1/wechat/version-match")
    @authorized(auth, (ROLE_AGENT, ROLE_CONSOLE, ROLE_INSTALLER), action="wechat.version_match")
    async def wechat_version_match(request: Request):                             # type: ignore[no-untyped-def]
        # R6-86 承接 —— 事实来源 = **本机当前实际安装**(会话代理按 03 §2.9.1 三来源定位),`wechat_install` 只是上次记档:
        #   · 全新机器 / 安装器没跑过检测:行为空,原逻辑恒 NOT_INSTALLED,把装着 4.1.12.26 的机器也引去「重装」;
        #   · 用户事后自己升级或卸载了微信:行是陈旧的,按行判会放过不该放的版本;
        #   · 会话代理不在线(没登录桌面):没有事实来源,只能按记档判,不猜。
        installed = d.wechat_store.install()
        if d.hub.user_agent_online:
            try:
                loc = await via_pipe("wechat.locate", {}, timeout_s=TIMEOUT_S["wechat_read"], request=request)
            except WaError:
                loc = None                                            # 探测失败 ⇒ 退回记档,不把错误抛给向导
            if isinstance(loc, dict):
                if loc.get("installed") and loc.get("version"):
                    d.wechat_store.put_install(path=loc.get("path"), version=loc.get("version"),
                                               exe_version=loc.get("version"), data_root=loc.get("data_root"),
                                               data_dir=loc.get("data_dir"), appdata_dir=loc.get("appdata_dir"))
                    installed = d.wechat_store.install()
                elif loc.get("installed") is False:
                    installed = {}                                    # 本机确实没装(含事后卸载):旧行不作数(空 dict ≠ None,不回退查表)
        return d.wechat_store.version_match(bundled_version=svc._bundled_version(d), installed=installed,
                                            wxkey_dlls=d.cfg.wechat.wxkey_dlls)

    @app.get("/wa/v1/wechat/profiles")
    @authorized(auth, (ROLE_AGENT,), action="wechat.profiles")
    async def wechat_profiles(request: Request):                                  # type: ignore[no-untyped-def]
        return {"profiles": d.wechat_store.profiles()}

    @app.post("/wa/v1/wechat/login/start")
    @wa_response(accepted)
    async def wechat_login_start(request: Request):                               # type: ignore[no-untyped-def]
        auth(request, (ROLE_AGENT,), action="wechat.login_start")
        _wechat_enabled_guard()
        body = await svc._json(request)
        # R6-58 (at) ②取用顺序落地处:按 account_id 算好「该 wxid 行值 / 配置默认」随管道参数带下去,
        # 会话代理只应用(WeChatBackend.set_main_wnd_class),自己不碰 DB
        main_wnd_class = d.wechat_store.effective_main_wnd_class_for_account(
            body.get("account_id"), default=d.cfg.wechat.main_wnd_class)
        return await via_pipe("wechat.login.start", {"account_id": body.get("account_id"),
                                                    "login_session_id": body.get("login_session_id"),
                                                    "main_wnd_class": main_wnd_class,
                                                    "supported_versions": [row["version"] for row in d.wechat_store.matrix()
                                                                           if row.get("status") == "verified"]},
                             timeout_s=TIMEOUT_S["wechat_login_start"], request=request)

    @app.post("/wa/v1/wechat/login/cancel")
    async def wechat_login_cancel(request: Request):                              # type: ignore[no-untyped-def]
        try:
            auth(request, (ROLE_AGENT,), action="wechat.login_cancel")
            body = await svc._json(request)
            out = await via_pipe("wechat.login.cancel", {"login_session_id": body.get("login_session_id")},
                                 timeout_s=TIMEOUT_S["wechat_read"], request=request)
        except WaError as e:
            return fail(e, request)
        target = out.pop("_narrator_target", None)
        if isinstance(out, dict) and out.get("narrator_stop_pending", False):
            if d.hub.cleanup_manager is None:
                await _kill_narrator_from_service(request, target)
            # 未经 user 复核的本地账目仍是 pending；服务调用返回不冒充交接完成。
            out["cleanup_pending"] = True
        return out

    async def _kill_narrator_from_service(request: Request, target: Any) -> bool:
        """R6-89:会话代理停不掉讲述人 ⇒ 服务(提权)结束;记审计。没有 killer(测试/--dev)直接 False。"""
        ok = False
        if d.narrator_killer is not None and isinstance(target, dict):
            try:
                ok = await asyncio.to_thread(d.narrator_killer, target)
            except Exception:
                log.exception("Owned Narrator cleanup failed")
        d.audit.record(actor="system", action="wechat.narrator_stop", result="OK" if ok else "FAILED",
                       trace_id=getattr(request.state, "trace_id", None))
        return ok

    @app.get("/wa/v1/wechat/login/status")
    async def wechat_login_status(request: Request):                              # type: ignore[no-untyped-def]
        try:
            # 01 §2.5 白名单③ / 05 §3.2 R6-5:登录流只读状态控制台可直调(向导刷新/步④ 讲述人状态);写动作仍只 A
            role = auth(request, (ROLE_AGENT, ROLE_CONSOLE), action="wechat.login_status")
            advance = role == ROLE_AGENT
            out = await via_pipe("wechat.login.status", {"advance": advance},
                                 timeout_s=TIMEOUT_S["wechat_read" if advance else "wechat_snapshot"], request=request)
        except WaError as e:
            return fail(e, request)
        # R6-58 (au) 跟进:05 §2.4.4 ⑤⑥ 取钥成功即算一次完整登录 ——「刚进 ready」这一次(一次性标记,
        # 不是每次轮询都记)落 wechat_profiles.login_count/last_login_ms/last_wxkey_dll(结果随响应带回,
        # 由服务落库;会话代理不碰 DB)。两个内部字段用完即弹出,不进 #33 的公开响应形状。
        just_became_ready = out.pop("just_became_ready", False)
        wechat_version = out.pop("wechat_version", None)
        target = out.pop("_narrator_target", None)
        if advance and d.hub.cleanup_manager is None and (out.get("narrator") or {}).get("stop_pending"):
            if await _kill_narrator_from_service(request, target):
                out["narrator"] = {**out["narrator"], "state": "stopped", "stop_pending": False}
        if advance and just_became_ready and out.get("wxid") and out.get("account_id"):
            d.wechat_store.record_login(wxid=out["wxid"], account_id=out["account_id"],
                                        wechat_version=wechat_version, wxkey_dll=(out.get("key") or {}).get("dll"))
        return out

    @app.post("/wa/v1/wechat/update-block")
    async def wechat_update_block(request: Request):                              # type: ignore[no-untyped-def]
        """#33b:**执行体 = svc**(整机 hosts 要 LocalSystem)。"""
        try:
            auth(request, (ROLE_AGENT, ROLE_CONSOLE), action="wechat.update_block")
            body = await svc._json(request)
            out = d.hosts_block.apply(bool(body.get("enable")))
        except WaError as e:
            return fail(e, request)
        if out["result"] == "blocked_by_policy":
            d.alerts.firing(A.H21_WECHAT_HOSTS_BLOCK_FAILED, subject="host",
                            evidence={"reason": out.get("reason"), "domains": out.get("domains")})
        else:
            d.alerts.resolve(A.H21_WECHAT_HOSTS_BLOCK_FAILED, subject="host")
        return out

    @app.post("/wa/v1/wechat/bind")
    async def wechat_bind(request: Request):                                      # type: ignore[no-untyped-def]
        """#33c(R3-2):``identified`` 相位后 Agent 调它把 ``wxid`` 绑到 ``wxNN``;同 ``wxid`` 重绑幂等。"""
        try:
            auth(request, (ROLE_AGENT,), action="wechat.bind")
            body = await svc._json(request)
            out = d.wechat_store.bind(wxid=str(body["wxid"]), account_id=str(body["account_id"]))
            if d.hub.user_agent_online:                                            # 让后续 login/status 带上 wxid
                try:
                    bind_resp = await via_pipe("wechat.bind", out, timeout_s=TIMEOUT_S["wechat_read"], request=request)
                    # R6-58 (at) ①:该 wxid 此刻实测到的主窗口类名随响应带回(经现有 main_window() 协议探测),
                    # 服务侧落库;落空(未测到)时 record_main_wnd_class 自己会跳过,不覆盖已有实测值
                    d.wechat_store.record_main_wnd_class(out["wxid"], bind_resp.get("main_wnd_class"))
                except WaError:
                    pass
        except KeyError as e:
            return fail(WaError(INVALID_ARGS, f"缺少字段 {e}", reason="missing_field"), request)
        except WaError as e:
            return fail(e, request)
        return out

    @app.post("/wa/v1/wechat/logout")
    async def wechat_logout(request: Request):                                    # type: ignore[no-untyped-def]
        return await call_user(request, "wechat.logout", (ROLE_AGENT,))

    @app.post("/wa/v1/wechat/key/retry")
    async def wechat_key_retry(request: Request):                                 # type: ignore[no-untyped-def]
        return await call_user(request, "wechat.key.retry", (ROLE_AGENT, ROLE_CONSOLE),
                               action="wechat.key_retry", timeout="wechat_login_start")  # 01 §2.5 ③:人工动作,控制台可调

    @app.get("/wa/v1/wechat/ui-visible")
    async def wechat_ui_visible(request: Request):                                # type: ignore[no-untyped-def]
        return await call_user(request, "wechat.ui-visible", (ROLE_AGENT, ROLE_CONSOLE),
                               action="wechat.ui_visible", timeout="wechat_read")  # 01 §2.5 ③:只读,控制台可调

    @app.post("/wa/v1/wechat/reinstall")
    @wa_response(accepted)
    async def wechat_reinstall(request: Request):                                 # type: ignore[no-untyped-def]
        """#37 **混合端点**:``user``(UI 引导)+ ``svc``(备份/安装);**每步用户确认**(00 §11.8 [WXVER])→ ``202``,进度经 #33。"""
        auth(request, (ROLE_CONSOLE,), action="wechat.reinstall")
        body = await svc._json(request)
        d.wechat_store.put_install(backup_dir=body.get("backup_dir"))          # 服务半:记备份目录
        return await via_pipe("wechat.reinstall", {"installer": body.get("installer")},
                             timeout_s=TIMEOUT_S["wsl"], request=request)

    @app.post("/wa/v1/wechat/send")
    @wa_response()
    async def wechat_send(request: Request):                                      # type: ignore[no-untyped-def]
        """#38 **仅 A**;**不重试**(重试由上层幂等决定 —— 微信发送重试会重复发)。"""
        auth(request, (ROLE_AGENT,), action="wechat.send")
        body = await svc._json(request)
        return await via_pipe("wechat.send", {
            "session_name": body.get("session_name"), "text": body.get("text"),
            "image_path": body.get("image_path"), "idempotency_key": body.get("idempotency_key"),
            "confirm_timeout_ms": body.get("confirm_timeout_ms") or d.cfg.wechat.confirm_timeout_ms},
            timeout_s=TIMEOUT_S["wechat_send"], request=request)

    @app.get("/wa/v1/wechat/read")
    async def wechat_read(request: Request, talker: Optional[str] = None, since_seq: Optional[int] = None,
                          limit: Optional[int] = None):                           # type: ignore[no-untyped-def]
        return await call_user(request, "wechat.read", (ROLE_AGENT,),
                               timeout="wechat_read_scan", talker=talker, since_seq=since_seq, limit=limit)

    @app.get("/wa/v1/wechat/media/{key}")
    async def wechat_media(key: str, request: Request):                           # type: ignore[no-untyped-def]
        try:
            auth(request, (ROLE_AGENT,), action="wechat.media", target=key)
            out = await via_pipe("wechat.media", {"key": key}, timeout_s=TIMEOUT_S["wechat_read"], request=request)
        except WaError as e:
            return fail(e, request)
        import base64
        quality = out.get("quality")
        headers = {"X-WeChat-Image-Quality": quality} if quality in ("original", "hd", "thumb") else None
        return Response(content=base64.b64decode(out["b64"]),
                        media_type=out.get("content_type", "image/jpeg"), headers=headers)

    @app.get("/wa/v1/wechat/sessions")
    async def wechat_sessions(request: Request, keyword: Optional[str] = None, limit: int = 100):   # type: ignore[no-untyped-def]
        return await call_user(request, "wechat.sessions", (ROLE_AGENT,),
                               timeout="wechat_read", keyword=keyword, limit=limit)

    @app.get("/wa/v1/wechat/screenshot")
    async def wechat_screenshot(request: Request):                                # type: ignore[no-untyped-def]
        try:
            auth(request, (ROLE_AGENT,), action="wechat.screenshot")
            out = await via_pipe("wechat.screenshot", {}, timeout_s=TIMEOUT_S["wechat_read"], request=request)
        except WaError as e:
            return fail(e, request)
        import base64
        return Response(content=base64.b64decode(out["b64"]), media_type="image/png")

    def wechat_settings(_=None):
        w = d.cfg.wechat
        return {"enabled": w.enabled, "keep_awake_mode": w.keep_awake_mode,
                "narrator_min_seconds": w.narrator_min_seconds, "poll_interval_s": w.poll_interval_s}

    @app.get("/wa/v1/settings/wechat")
    @authorized(auth, (ROLE_CONSOLE,), action="settings.wechat.get")
    async def settings_wechat_get(request: Request):                              # type: ignore[no-untyped-def]
        return wechat_settings()

    @app.put("/wa/v1/settings/wechat")
    @wa_response(wechat_settings)
    async def settings_wechat_put(request: Request):                              # type: ignore[no-untyped-def]
        """#43:``winagent.toml [wechat]`` 的**受控子集**;``enabled`` 改动后通知会话代理起/停模块。"""
        allow = ("enabled", "keep_awake_mode", "narrator_min_seconds", "poll_interval_s")
        auth(request, (ROLE_CONSOLE,), action="settings.wechat.put")
        body = await svc._json(request)
        bad = [k for k in body if k not in allow]
        if bad:
            raise WaError(INVALID_ARGS, f"{bad} 不在 #43 的受控子集 {allow} 内", reason="key_not_allowed")
        was = d.cfg.wechat.enabled
        d.cfg = d.cfg.with_wechat(**body)
        d.db.put_setting("wechat.enabled_snapshot", d.cfg.wechat.enabled, updated_by="console")
        if d.config_path:                                                      # R6-88:真值写回 toml,重启不丢
            try:
                await asyncio.to_thread(svc.write_toml_keys, d.config_path, "wechat",
                                        {k: getattr(d.cfg.wechat, k) for k in body})
            except OSError as e:
                raise WaError(INTERNAL, f"winagent.toml 写回失败:{e}", reason="config_write_failed") from e
        if was != d.cfg.wechat.enabled:
            if not d.cfg.wechat.enabled:
                d.power.restore()                                              # 关模块即还原电源计划(04 §2.5.1)
                d.hosts_block.apply(False)                                     # 并成对删 hosts 屏蔽行(#33b)
            if d.hub.user_agent_online:
                try:
                    await via_pipe("wechat.module", {"enabled": d.cfg.wechat.enabled},
                                   timeout_s=TIMEOUT_S["wsl"], request=request)
                except WaError:
                    pass
