from __future__ import annotations
import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .backends import ContainerInfo, ContainerSpec, FakeContainers

log = logging.getLogger("qtrade.runtime")

PORT_BASE = {"adb": 16000, "stream": 16500, "frida": 16600, "ws": 16100, "http": 16200, "webui": 16300}
ADB_SERVER_PORT = 16000                 # 04 §2.7.4:WSL 内 adb server(Agent 拥有;不用默认 5037)
SEQ_MIN, SEQ_MAX = 1, 98                # 16099 = 安装自检临时 redroid(03)
INSPECT_CACHE_MS = 5000

AccountRow = dict[str, Any]


def port_plan(channel: str, seq: int) -> dict[str, Any]:
    """02 §2.2.4 唯一算法。返回含冗余 ``adb_serial``(``127.0.0.1:160NN``,04-P7)。"""
    if not (SEQ_MIN <= int(seq) <= SEQ_MAX):
        raise ValueError(f"seq 须在 {SEQ_MIN}..{SEQ_MAX}(16000=adb server,16099=安装自检),得到 {seq}")
    seq = int(seq)
    if channel == "qidian":
        return {"adb": PORT_BASE["adb"] + seq, "stream": PORT_BASE["stream"] + seq, "frida": PORT_BASE["frida"] + seq,
                "adb_serial": f"127.0.0.1:{PORT_BASE['adb'] + seq}"}
    if channel == "qq":
        return {"ws": PORT_BASE["ws"] + seq, "http": PORT_BASE["http"] + seq, "webui": PORT_BASE["webui"] + seq}
    if channel == "wechat":
        return {}                        # 无端口(chatlog 固定 5030,由 WinAgent 会话代理管)
    raise ValueError(f"unknown channel {channel!r}")


def seq_of(account_id: str) -> int:
    return int(account_id[2:])


def container_name(account_id: str) -> str:
    return f"qtrade-{account_id}"


def data_dir(accounts_dir: str, account_id: str) -> str:
    return f"{accounts_dir}/{account_id}/data"


@dataclass
class RuntimeInfo:
    exists: bool
    running: bool
    container: str
    container_id: Optional[str] = None
    exit_code: Optional[int] = None
    oom_killed: bool = False
    ports: dict[str, Any] = field(default_factory=dict)
    data_dir: Optional[str] = None
    checked_ms: int = 0

class ContainerLifecycle:
    # ---- 推导
    @staticmethod
    def port_plan(channel: str, seq: int) -> dict[str, Any]:
        return port_plan(channel, seq)

    def data_dir(self, account_id: str) -> str:
        return data_dir(self.cfg.runtime.accounts_dir, account_id)

    def _serial(self, acct: AccountRow) -> str:
        return f"127.0.0.1:{PORT_BASE['adb'] + int(acct['seq'])}"

    def spec_for(self, acct: AccountRow, *, props: Optional[dict[str, str]] = None, mac: Optional[str] = None) -> ContainerSpec:
        ch, seq, aid = acct["channel"], int(acct["seq"]), acct["id"]
        rt = self.cfg.runtime
        dd = self.data_dir(aid)
        if ch == "qidian":
            w, h = rt.qidian_resolution.split("x")
            base = {"androidboot.redroid_width": w, "androidboot.redroid_height": h, "androidboot.redroid_dpi": str(rt.qidian_dpi),
                    "androidboot.redroid_gpu_mode": rt.gpu_mode, "androidboot.use_memfd": "true",
                    "ro.enable.native.bridge.exec": "1", "ro.dalvik.vm.native.bridge": "libnb.so"}
            base.update(props or {})            # device_profiles → ro.product.* / ro.serialno / fingerprint(05 §2.5.1)
            return ContainerSpec(name=container_name(aid), image=rt.redroid_image, ports={PORT_BASE["adb"] + seq: 5555}, volumes={dd: "/data"},
                                 mem_limit_mb=int(acct.get("mem_limit_mb") or rt.qidian_mem_limit_mb), props=base, mac=mac)
        if ch == "qq":
            identity = json.loads(acct.get("identity_json") or "{}")
            uin = str(identity.get("qq_uin") or acct.get("self_uid") or "")
            if uin and (not uin.isascii() or not uin.isdigit()):
                raise ValueError("Invalid QQ identity")
            return ContainerSpec(name=container_name(aid), image=rt.napcat_image,
                                 ports={PORT_BASE["ws"] + seq: 3001, PORT_BASE["http"] + seq: 3000, PORT_BASE["webui"] + seq: 6099},   # WebUI 始终映射(C-35)
                                 volumes={f"{dd}/qq_data": "/app/.config/QQ", f"{dd}/napcat_config": "/app/napcat/config"},
                                 mem_limit_mb=int(acct.get("mem_limit_mb") or rt.qq_mem_limit_mb), privileged=False,
                                 env={"ACCOUNT": uin} if uin else {})
        raise ValueError(f"{ch} 账号的 runtime 在 WinAgent 侧(host=windows),本模块不编排")

    # ---- inspect(缓存 ≤ 5 s)
    async def inspect(self, acct: AccountRow, *, fresh: bool = False) -> RuntimeInfo:
        aid = acct["id"]
        now = self._clock()
        hit = self._inspect_cache.get(aid)
        if hit and not fresh and now - hit[0] <= INSPECT_CACHE_MS:
            return hit[1]
        ci: Optional[ContainerInfo] = await self._containers.inspect(container_name(aid))
        info = RuntimeInfo(exists=ci is not None, running=bool(ci and ci.running), container=container_name(aid),
                           container_id=ci.id if ci else None, exit_code=ci.exit_code if ci else None, oom_killed=bool(ci and ci.oom_killed),
                           ports=port_plan(acct["channel"], int(acct["seq"])), data_dir=self.data_dir(aid), checked_ms=now)
        self._inspect_cache[aid] = (now, info)
        return info

    # ---- 编排
    async def provision(self, acct: AccountRow, *, props: Optional[dict[str, str]] = None, mac: Optional[str] = None) -> RuntimeInfo:
        """建卷目录 + 容器(不存在才 create,不 start)。"""
        info = await self.inspect(acct, fresh=True)
        self._fs.ensure_dir(self.data_dir(acct["id"]))
        self._fs.ensure_dir(f"{self.cfg.runtime.accounts_dir}/{acct['id']}/tmp")
        if not info.exists:
            spec = self.spec_for(acct, props=props, mac=mac)
            cid = await self._containers.create(spec)
            self._store.upsert_runtime(acct["id"], kind=self._store.RUNTIME_KIND[acct["channel"]], container_id=cid, container_name=spec.name,
                                       image_ref=spec.image, data_dir=self.data_dir(acct["id"]), mem_limit_mb=spec.mem_limit_mb)
            info = await self.inspect(acct, fresh=True)
        return info

    def _napcat_config_path(self, acct: AccountRow, filename: str) -> str:
        seq = int(acct["seq"])
        if acct.get("channel") != "qq" or not 1 <= seq <= 98 or acct["id"] != f"qq{seq:02d}":
            raise ValueError("Invalid QQ account")
        return f"{self.data_dir(acct['id'])}/napcat_config/{filename}"

    def napcat_webui_enabled(self, acct: AccountRow) -> bool:
        try:
            config = self._fs.read_json(self._napcat_config_path(acct, "webui.json"))
        except OSError:
            return False
        return bool(config) and config.get("disableWebUI", False) is False

    async def napcat_webui_is_enabled(self, acct: AccountRow) -> bool:
        """以容器里的配置为准。宿主读不到 root:600 时不能当成已关闭，否则每次打开都会重启容器。"""
        try:
            config = await self._read_napcat_config(acct, "webui.json")
        except Exception:
            return False
        return bool(config) and config.get("disableWebUI", False) is False

    async def wait_napcat_webui(self, port: int, *, timeout_s: float = 25) -> bool:
        """等本机工作台真正返回页面。假容器没有端口，直接视为就绪。"""
        if isinstance(self._containers, FakeContainers):
            return True
        url = f"http://127.0.0.1:{int(port)}/webui"
        deadline = time.monotonic() + timeout_s

        def once() -> bool:
            import urllib.error
            import urllib.request
            try:
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=2) as resp:
                    return resp.status < 500
            except urllib.error.HTTPError as exc:
                return exc.code < 500
            except Exception:
                return False

        while time.monotonic() < deadline:
            if await asyncio.to_thread(once):
                return True
            await asyncio.sleep(0.4)
        return False

    def _serial_ctx(self):
        return self.start_lock if self.cfg.runtime.start_serial else contextlib.nullcontext()

    async def start(self, acct: AccountRow, *, props: Optional[dict[str, str]] = None, mac: Optional[str] = None) -> RuntimeInfo:
        """在全局 ``start_lock`` 里:先 ``_purge_ephemeral``(崩溃残留补清,§2.2.4)→ provision → docker start → (企点)adb connect。"""
        async with self._serial_ctx():
            self._starting_now += 1
            self.max_concurrent_starts = max(self.max_concurrent_starts, self._starting_now)
            try:
                await self._purge_ephemeral(acct)
                if acct["channel"] == "qq":
                    await self.prepare_napcat(acct)
                info = await self.provision(acct, props=props, mac=mac)
                if not info.running:
                    await self._containers.start(info.container)
                if acct["channel"] == "qidian":
                    await self._adb.connect(self._serial(acct))
                self.start_count += 1
                self._store.upsert_runtime(acct["id"], kind=self._store.RUNTIME_KIND[acct["channel"]], last_started_ms=self._clock())
                return await self.inspect(acct, fresh=True)
            finally:
                self._starting_now -= 1

    async def wait_boot(self, acct: AccountRow) -> bool:
        """05 §2.1.1 ⑤ / 04 H05:轮询 ``sys.boot_completed=1``,超时 ``[runtime] boot_timeout_s``(默认 180)→ False(调用方置 error(BOOT_TIMEOUT))。"""
        serial = self._serial(acct)
        deadline = self._clock() + self.cfg.runtime.boot_timeout_s * 1000
        while True:
            v = (await self._adb.shell(serial, "getprop sys.boot_completed")).strip()
            if v == "1":
                self._store.upsert_runtime(acct["id"], kind="redroid", last_boot_completed_ms=self._clock())
                return True
            if self._clock() >= deadline:
                return False
            await asyncio.sleep(self._boot_poll_s)

    async def stop(self, acct: AccountRow, *, graceful: bool = True) -> RuntimeInfo:
        """停容器(不串行)。``_purge_ephemeral`` 由账号状态机在置 ``stopped`` 之后、释放额度之前调(05 §2.5.7 / 02 §2.2.4)。"""
        info = await self.inspect(acct, fresh=True)
        if info.exists and info.running:
            await self._containers.stop(info.container, timeout_s=30 if graceful else 5)
        return await self.inspect(acct, fresh=True)

    async def restart_napcat_qr(self, acct: AccountRow, current_attempt: Callable[[], bool]) -> bool:
        """Restart only the registered container, never rebuild it or purge its data."""
        if acct.get("channel") != "qq":
            raise ValueError("napcat_recovery_wrong_channel")
        async with self._serial_ctx():
            registered = self._store.get_runtime(acct["id"]) or {}
            observed = await self._containers.inspect(container_name(acct["id"]))
            cid = registered.get("container_id") or ""
            if not (observed and observed.name == registered.get("container_name") == container_name(acct["id"])
                    and observed.id and (cid == observed.id or len(observed.id) >= 12 and cid.startswith(observed.id))):
                raise RuntimeError("napcat_recovery_owner_changed")
            if not current_attempt():
                return False
            if observed.running:
                await self._containers.stop(observed.name, timeout_s=10)
            stopped = await self._containers.inspect(observed.name)
            if not current_attempt():
                return False
            if not stopped or stopped.id != observed.id or stopped.running:
                raise RuntimeError("napcat_recovery_stop_failed")
            await self._containers.start(observed.name)
            self._inspect_cache.pop(acct["id"], None)
            live = await self._containers.inspect(observed.name)
            if not live or live.id != observed.id or not live.running:
                raise RuntimeError("napcat_recovery_start_failed")
            return True

    async def restart(self, acct: AccountRow) -> RuntimeInfo:
        await self.stop(acct, graceful=True)
        await self._purge_ephemeral(acct)
        return await self.start(acct)

    async def destroy(self, acct: AccountRow, *, keep_data: bool = True) -> None:
        """删容器;``keep_data=True`` 保留卷目录(基线 §11.7 [KEEPVOL],#7 软删默认)。"""
        info = await self.inspect(acct, fresh=True)
        if info.exists:
            if info.running:
                await self._containers.stop(info.container, timeout_s=10)
            await self._containers.remove(info.container, volumes=not keep_data)
        await self._purge_ephemeral(acct)
        self._inspect_cache.pop(acct["id"], None)

    async def dockerd_ok(self) -> bool:
        try:
            return await self._containers.ping()
        except Exception:
            return False

    def _network_audit(self, acct, action, result, detail):
        self._store.insert_audit(kind="system", transport="system", actor="system:runtime", action=action,
                                 account_id=acct["id"], result_code=result, detail=detail, now_ms=self._clock())
