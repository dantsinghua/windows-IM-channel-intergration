"""runtime(02 §2.2.4):docker 编排 + 端口按序号推导(00 §3,不查表)+ 卷目录 + ``_purge_ephemeral`` + 企点 ``ensure_root``(06 §2.9.5)。

- 端口推导唯一算法(C-07):``seq = int(account_id[2:])``;qidian ``adb=16000+seq stream=16500+seq frida=16600+seq``;qq ``ws=16100+seq http=16200+seq webui=16300+seq``;
  wechat 无端口;16000 = WSL 内 adb server、16099 = 安装自检临时 redroid ⇒ seq ∈ 1..98。``account_runtime`` 冗余存推导值,真值永远是推导。
- 容器参数必带 ``ulimits core=0``(§2.8.8 L1);``restart=no``(H04 由 Agent 退避重拉)。
- 并发:**启动串行**(A.5 峰值内存翻倍)—— 全局一把 ``start_lock``;停/删不串行。每账号 inspect 缓存 ≤ 5 s。
- ``_purge_ephemeral(acct)``:清可再生临时数据(①容器内 /data/local/tmp/* ②宿主 accounts/<id>/tmp/ ③media/tmp 里属于该账号的 ④frida 转发 ⑤/data/local/tmp/*.js);
  **绝不动** /data 卷、accounts/<id>/data/、agent.db、已入库 media、device_profiles、Vault;幂等;容器不在时跳过容器内那步;记审计 ``runtime.purge_ephemeral``。
- ``ensure_root(acct)``(唯一出处 06 §2.9.5,三步逐字):``health.mark_rooting`` → ``adb root`` → 容器内 ``stop adbd; start adbd`` → 宿主只对本账号 ``disconnect/connect``
  → 判据 ``whoami == root``。**本路径绝不 kill-server**(共享恢复能力仅限 H06 受控协调器)。失败只发 warn ``QIDIAN_NOT_ROOT``、state 仍 running(R6-32)。
"""
from __future__ import annotations
import asyncio
import base64
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from ..alerts import QIDIAN_NOT_ROOT
from ..config import H05_BOOT_POLL_S, AgentConfig
from .backends import AdbBackend, ContainerBackend, ContainerInfo, ContainerSpec, FakeContainers
from . import apk
from .network import probe_qidian_network
from .containers import (ADB_SERVER_PORT, AccountRow, ContainerLifecycle, INSPECT_CACHE_MS, PORT_BASE,
                         RuntimeInfo, SEQ_MAX, SEQ_MIN, container_name, data_dir, log, port_plan, seq_of)
from .hostfs import FakeFs, Fs, RealFs, contextlib, shutil, tempfile

# ---------------------------------------------------------------------- Runtime
class Runtime(ContainerLifecycle):
    def __init__(self, *, containers: ContainerBackend, adb: AdbBackend, cfg: AgentConfig, health, alerts, store,
                 clock: Callable[[], int] = lambda: int(time.time() * 1000), fs: Optional[Fs] = None, boot_poll_s: float = H05_BOOT_POLL_S,
                 adbkeyboard_apk: Optional[str] = None):
        self._containers, self._adb = containers, adb
        self.cfg = cfg
        self._health, self._alerts = health, alerts
        self._store = store
        self._clock = clock
        self._fs: Fs = fs or RealFs()
        self._boot_poll_s = boot_poll_s
        self._adbkeyboard_apk = adbkeyboard_apk
        self.start_lock = asyncio.Lock()                       # A.5:启动全局串行
        self._inspect_cache: dict[str, tuple[int, RuntimeInfo]] = {}
        self.qidian_root_fail_streak: dict[str, int] = {}      # 04 H06 (b):内存态、按 account_id 一个整数、不落库
        self.h06_fail_streak: dict[str, int] = {}              # 04 H06 (a)
        self.start_count = 0
        self.max_concurrent_starts = 0
        self._starting_now = 0

    _WEBUI_TOKEN_RE = re.compile(r"WebUi Token:\s*([0-9a-fA-F]{8,64})")

    async def napcat_webui_access_token(self, acct: AccountRow) -> str:
        """工作台地址自己带上令牌。文件里没有时，用这次容器启动日志里的那一个，并写回去。"""
        if isinstance(self._containers, FakeContainers):
            return ""
        config = await self._read_napcat_config(acct, "webui.json")
        token = config.get("token")
        if isinstance(token, str) and re.fullmatch(r"[0-9a-fA-F]{8,64}", token):
            return token
        logs = getattr(self._containers, "logs", None)
        found = ""
        if logs is not None:
            raw = re.sub(r"\x1b\[[0-9;]*m", "", await logs(container_name(acct["id"])))
            hits = self._WEBUI_TOKEN_RE.findall(raw)
            if hits:
                found = hits[-1]
        if not found:
            return ""
        config["token"] = found
        await self._write_napcat_config(acct, "webui.json", config)
        return found

    def napcat_webui_token(self, acct: AccountRow) -> str:
        try:
            value = self._fs.read_json(self._napcat_config_path(acct, "webui.json")).get("token")
        except OSError:
            # 容器里的 webui.json 常是 root 所有,宿主读不到。没有 token 就改读 NapCat 自己写下的二维码。
            return ""
        return value if isinstance(value, str) else ""

    async def _read_napcat_config(self, acct: AccountRow, filename: str) -> dict[str, Any]:
        """宿主文件被容器写成 root:600 时，改从运行中的容器里读。"""
        path = self._napcat_config_path(acct, filename)
        try:
            return self._fs.read_json(path)
        except OSError:
            await self._relax_napcat_config(acct)
            try:
                return self._fs.read_json(path)
            except OSError:
                pass
            raw = await self._containers.exec(container_name(acct["id"]), f"cat /app/napcat/config/{filename}")
            if not raw.strip():
                return {}
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("Invalid NapCat configuration")
            return data

    async def _write_napcat_config(self, acct: AccountRow, filename: str, value: dict[str, Any]) -> None:
        path = self._napcat_config_path(acct, filename)
        try:
            self._fs.write_json(path, value)
            return
        except OSError as exc:
            log.info("宿主写不了 NapCat 配置 %s，改在容器内写: %s", filename, type(exc).__name__)
        import base64
        blob = base64.b64encode(json.dumps(value, ensure_ascii=False).encode()).decode()
        dest = f"/app/napcat/config/{filename}"
        await self._relax_napcat_config(acct)
        await self._containers.exec(container_name(acct["id"]), f"echo {blob} | base64 -d > {dest}")

    async def _relax_napcat_config(self, acct: AccountRow) -> None:
        """NapCat 以 root 把配置写成 600。放宽成任何人可读可写，干净机器上不用手工 chown。"""
        await self._containers.exec(container_name(acct["id"]), "chmod -R a+rwX /app/napcat/config")

    async def prepare_napcat(self, acct: AccountRow) -> None:
        """启动前落实官方 4.18.28 配置；不清 QQ 数据，不覆盖其它配置键。"""
        # 官方 Docker entrypoint 在 napcat.json 不存在时复制整套模板；先保留/建立
        # 官方允许的默认配置，避免首次解压覆盖下面已写好的 OneBot/WebUI 配置。
        core = await self._read_napcat_config(acct, "napcat.json")
        await self._write_napcat_config(acct, "napcat.json", core)
        webui = await self._read_napcat_config(acct, "webui.json")
        webui.update({"host": "0.0.0.0", "port": 6099, "disableWebUI": False})
        token = webui.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-fA-F]{8,64}", token):
            webui["token"] = secrets.token_hex(4)
        await self._write_napcat_config(acct, "webui.json", webui)
        identity = json.loads(acct.get("identity_json") or "{}")
        uin = str(identity.get("qq_uin") or acct.get("self_uid") or "")
        if uin and (not uin.isascii() or not uin.isdigit()):
            raise ValueError("Invalid QQ identity")
        filenames = ["onebot11.json"] + ([f"onebot11_{uin}.json"] if uin else [])
        for filename in filenames:
            config = await self._read_napcat_config(acct, filename)
            network = config.setdefault("network", {})
            for key, port in (("websocketServers", 3001), ("httpServers", 3000)):
                servers = network.setdefault(key, [])
                server = next((s for s in servers if s.get("port") == port), None)
                if server is None:
                    server = {"name": f"qtrade-{key}", "port": port, "token": ""}
                    servers.append(server)
                server.update({"enable": True, "host": "0.0.0.0", "messagePostFormat": "array", "debug": False})
                if key == "websocketServers":
                    server.update({"reportSelfMessage": True, "heartInterval": 5000})
            await self._write_napcat_config(acct, filename, config)

    def napcat_onebot_token(self, acct: AccountRow) -> Optional[str]:
        identity = json.loads(acct.get("identity_json") or "{}")
        uin = str(identity.get("qq_uin") or acct.get("self_uid") or "")
        filename = f"onebot11_{uin}.json" if uin and uin.isascii() and uin.isdigit() else "onebot11.json"
        try:
            config = self._fs.read_json(self._napcat_config_path(acct, filename))
        except OSError:
            return None
        for server in config.get("network", {}).get("websocketServers", []):
            if server.get("port") == 3001 and server.get("enable"):
                return server.get("token") or None
        return None

    async def read_napcat_qrcode(self, acct: AccountRow) -> bytes:
        self._napcat_config_path(acct, "webui.json")   # 账号路径/容器名校验
        from ..adapters.qq.login import MAX_QR_BYTES, NapCatLoginError
        try:
            # 固定路径、限长；不把 QR 写到 Agent 的文件或日志。
            raw = await asyncio.wait_for(self._containers.exec(container_name(acct["id"]),
                f"head -c {MAX_QR_BYTES + 1} /app/napcat/cache/qrcode.png | base64 -w0"), 5)
            data = base64.b64decode(raw.strip(), validate=True)
            if len(data) > MAX_QR_BYTES:
                raise ValueError
            return data
        except Exception:
            raise NapCatLoginError("qrcode_file_unavailable") from None

    async def set_napcat_webui(self, acct: AccountRow, enable: bool) -> bool:
        name = container_name(acct["id"])
        observed = await self._containers.inspect(name)
        if observed is None:
            raise RuntimeError("napcat container missing")
        if not observed.running:
            if not enable:
                return False
            await self._containers.start(name)
        config = await self._read_napcat_config(acct, "webui.json")
        confirmed_uid = acct.get("qq_confirmed_uid")
        if confirmed_uid is not None and (not isinstance(confirmed_uid, str) or not confirmed_uid.isascii() or not confirmed_uid.isdigit()):
            raise ValueError("Invalid confirmed QQ identity")
        current_attempt = acct.get("qq_login_current", lambda: True)
        async with self._serial_ctx():
            if not current_attempt():
                return False
            observed = await self._containers.inspect(container_name(acct["id"]))
            if not current_attempt():
                return False
            registered = self._store.get_runtime(acct["id"]) or {}
            cid = registered.get("container_id") or ""
            owned = (observed is not None and observed.name == registered.get("container_name") == container_name(acct["id"])
                     and observed.id and (cid == observed.id or
                     (len(observed.id) >= 12 and cid.startswith(observed.id))))
            if not owned:
                raise RuntimeError("QQ container ownership changed")
            if confirmed_uid is not None:
                current = self._store.get_account_full(acct["id"]) or {}
                if current.get("state") != "logging_in" or not observed.running:
                    raise RuntimeError("QQ container or login phase changed")
            # Only the inspected startup ACCOUNT proves what a restart will use.
            # A database UID alone cannot repair a container created without -q.
            rebuild = not enable and confirmed_uid is not None and observed.account_env != confirmed_uid
            if (config.get("disableWebUI", False) == (not enable)
                    and not acct.get("napcat_restart_required") and not rebuild):
                return False
            config["disableWebUI"] = not enable
            await self._write_napcat_config(acct, "webui.json", config)
            if observed.running:
                await self._containers.stop(container_name(acct["id"]), timeout_s=10)
                stopped = await self.inspect(acct, fresh=True)
                if not current_attempt():
                    return False
                if stopped.container_id != observed.id:
                    raise RuntimeError("QQ container identity changed while stopping")
                if stopped.running:
                    raise RuntimeError("QQ container did not stop")
                if rebuild:
                    await self._containers.remove(container_name(acct["id"]), volumes=False)
                    if (await self.inspect(acct, fresh=True)).exists:
                        raise RuntimeError("QQ container was not removed")
                    if not current_attempt():
                        return False
                    spec = self.spec_for(acct | {"self_uid": confirmed_uid})
                    spec.image = registered.get("image_ref") or spec.image
                    new_id = await self._containers.create(spec)
                    self._store.upsert_runtime(acct["id"], kind="napcat", container_id=new_id,
                                               container_name=spec.name, now_ms=self._clock())
                    if not current_attempt():
                        return False
                await self._containers.start(container_name(acct["id"]))
                self._inspect_cache.pop(acct["id"], None)
                if not (await self.inspect(acct, fresh=True)).running:
                    raise RuntimeError("QQ container did not start")
                return True
        return False

    async def ensure_root(self, acct: AccountRow) -> bool:
        """06 §2.9.5 唯一出处,三步逐字;判据 = ``whoami == root``。失败:warn ``QIDIAN_NOT_ROOT``、state 不动、永不 crit(R6-32)。"""
        aid, serial = acct["id"], self._serial(acct)
        self._health.mark_rooting(aid, self.cfg.health.adb_root_grace_s)       # 窗口起点 = ensure_root 开始(R6-32/R6-35)
        await self._adb.root(serial)                                           # adb -s 127.0.0.1:160NN root
        await self._adb.shell(serial, "stop adbd; start adbd")                 # ① 容器内重启 adbd
        await self._adb.disconnect(serial)                                     # ② 宿主只断该账号这一条连接
        await self._adb.connect(serial)                                        # ③ 宿主只重连该账号这一条连接
        whoami = (await self._adb.shell(serial, "whoami")).strip()
        subject = f"account:{aid}"
        if whoami == "root":
            self.qidian_root_fail_streak[aid] = 0
            self._alerts.resolve(QIDIAN_NOT_ROOT, subject=subject, account_id=aid)
            return True
        n = self.qidian_root_fail_streak[aid] = self.qidian_root_fail_streak.get(aid, 0) + 1
        self._alerts.firing(QIDIAN_NOT_ROOT, subject=subject, account_id=aid, hint_actions=["open_env"],
                            evidence={"whoami": whoami, "ensure_root_attempts": n, "db_visible": False})
        log.warning("ensure_root 失败 account=%s whoami=%r attempts=%d(state 保持 running,读取降级到控件树)", aid, whoami, n)
        return False

    async def check_qidian_network(self, acct: AccountRow) -> dict[str, Any]:
        """boot/root 后的一次启动前置；与周期宿主探测开关独立，不访问凭据。"""
        self._network_audit(acct, "runtime.network_probe.start", "OK", {"phase": "android_dns_tcp"})
        report = await probe_qidian_network(self._adb, self._serial(acct), self.cfg.probe.qidian_hosts)
        self._network_audit(acct, "runtime.network_probe", "OK" if report["ok"] else "NOT_READY", report)
        return report

    async def prepare_qidian(self, acct: AccountRow) -> None:
        """05 §2.1.1 ⑥：先查包，只给缺包的实例准备 APK 并安装，绝不清登录数据。"""
        serial = self._serial(acct)
        missing: list[str] = []
        for package in (apk.ADBKEYBOARD_PACKAGE, apk.QIDIAN_PACKAGE):
            try:
                if not await self._adb.package_installed(serial, package):
                    missing.append(package)
            except Exception as e:
                raise apk.ApkPreparationError("INSTALL_FAILED", f"无法确认 {package} 安装状态") from e
        sources: dict[str, Path] = {}
        for package in missing:
            if package == apk.ADBKEYBOARD_PACKAGE:
                path = Path(self._adbkeyboard_apk or apk.ADBKEYBOARD_APK)
                if not path.is_file():
                    raise apk.ApkPreparationError("APK_UNAVAILABLE", "随包 ADBKeyboard APK 不可用")
            else:
                path = await apk.qidian_apk(self.cfg.runtime, honor_env_proxy=self.cfg.net.honor_env_proxy)
            sources[package] = path
        for package, path in sources.items():
            try:
                await self._adb.install(serial, str(path), expected_package=package)
                if not await self._adb.package_installed(serial, package):
                    raise RuntimeError("安装后仍未找到应用")
            except Exception as e:
                raise apk.ApkPreparationError("INSTALL_FAILED", f"{package} 安装失败或安装后不可见") from e

    # ---- 清临时(E-19)
    async def _purge_ephemeral(self, acct: AccountRow) -> dict[str, Any]:
        aid, ch = acct["id"], acct["channel"]
        root = self.cfg.runtime.accounts_dir
        media_tmp = f"{os.path.dirname(root.rstrip('/'))}/media/tmp"
        freed = 0
        targets: list[str] = []
        info = await self.inspect(acct, fresh=True)
        if ch == "qidian" and info.running:
            serial = self._serial(acct)
            # ① 容器内截图 / uiautomator dump / frida gadget 临时;⑤ frida 注入的临时脚本 *.js 也在这条 rm 里
            await self._adb.shell(serial, "rm -rf /data/local/tmp/* /data/local/tmp/.study* 2>/dev/null")
            targets.append("container:/data/local/tmp")
            # ④ frida 转发
            await self._adb.forward_remove(serial, f"tcp:{PORT_BASE['frida'] + int(acct['seq'])}")
            targets.append(f"adb_forward:tcp:{PORT_BASE['frida'] + int(acct['seq'])}")
        elif ch == "qidian":
            targets.append("container:skipped(not running)")
        # ② 宿主 accounts/<id>/tmp/ 整目录清空
        freed += self._fs.purge_dir_contents(f"{root}/{aid}/tmp")
        targets.append(f"host:{root}/{aid}/tmp")
        # ③ media/tmp 里属于该账号的中间文件(按 account_id 前缀筛,不误删别账号在途下载)
        freed += self._fs.purge_prefixed(media_tmp, f"{aid}-")
        targets.append(f"host:{media_tmp}/{aid}-*")
        freed_mb = round(freed / 1048576, 3)
        self._store.insert_audit(kind="system", transport="system", actor="system:runtime", action="runtime.purge_ephemeral", account_id=aid,
                                 result_code="OK", detail={"account_id": aid, "freed_mb": freed_mb, "targets": targets}, now_ms=self._clock())
        return {"freed_mb": freed_mb, "targets": targets}
