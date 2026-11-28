from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Optional

from .backends import FirewallRuleSpec

# ---------------------------------------------------------------- Firewall
@dataclass
class FakeFirewall:
    """幂等语义按 04 §2.6.3:不存在则建、逐项比对不同才更新、全同不动;``blocked_by_policy`` 演组策略接管。"""
    rules: dict[str, FirewallRuleSpec] = field(default_factory=dict)
    blocked_by_policy: bool = False
    calls: list[tuple[str, str]] = field(default_factory=list)

    def get_rule(self, name: str) -> Optional[FirewallRuleSpec]:
        return self.rules.get(name)

    def put_rule(self, spec: FirewallRuleSpec) -> str:
        self.calls.append(("put", spec.name))
        if self.blocked_by_policy:
            return "blocked_by_policy"
        old = self.rules.get(spec.name)
        if old is None:
            self.rules[spec.name] = spec
            return "created"
        if old == spec:
            return "unchanged"
        self.rules[spec.name] = spec
        return "updated"

    def delete_rule(self, name: str) -> str:
        self.calls.append(("delete", name))
        if self.blocked_by_policy:
            return "blocked_by_policy"
        return "removed" if self.rules.pop(name, None) is not None else "absent"

# ---------------------------------------------------------------- Power
@dataclass
class FakePower:
    """``powercfg`` 六项 + ``SetThreadExecutionState``;``policy_locked`` 演组策略锁定电源计划(04 §2.5.1)。"""
    scheme: str = "381b4222-f694-41f0-9685-ff5bb260df2e"
    timeouts: dict[str, int] = field(default_factory=lambda: {
        "standby-timeout-ac": 30, "standby-timeout-dc": 15, "monitor-timeout-ac": 10,
        "monitor-timeout-dc": 5, "hibernate-timeout-ac": 180, "hibernate-timeout-dc": 60})
    system_required: bool = False
    display_required: bool = False
    policy_locked: bool = False
    changes: list[tuple[str, int]] = field(default_factory=list)

    def set_execution_state(self, *, system_required: bool, display_required: bool) -> None:
        self.system_required = system_required
        self.display_required = display_required

    def current_requests(self) -> dict[str, bool]:
        return {"system_required": self.system_required, "display_required": self.display_required}

    def active_scheme(self) -> str:
        return self.scheme

    def query_timeouts(self, scheme: str, items: tuple[str, ...]) -> dict[str, int]:
        return {i: self.timeouts.get(i, 0) for i in items}

    def change_timeout(self, scheme: str, item: str, value: int) -> None:
        if self.policy_locked:
            raise PermissionError("电源计划由公司策略管理")
        self.timeouts[item] = value
        self.changes.append((item, value))

# ---------------------------------------------------------------- Wsl
@dataclass
class FakeWsl:
    """``wsl.exe`` 与 ``.wslconfig``。🔴 ``shutdown_calls`` 用来在测试里断言「没有人偷偷 --shutdown」(00 §11.6)。"""
    wslconfig_text: str = "[wsl2]\nmemory=8GB\n"
    wslconfig_file: str = "%USERPROFILE%\\.wslconfig"
    distros: list[dict[str, Any]] = field(default_factory=lambda: [
        {"name": "qtrade", "running": False, "version": 2, "default": False, "user": "qtrade"}])
    uname: str = "6.6.87.2-binder+"
    filesystems: str = "nodev\tbinder\nnodev\ttmpfs\n"
    binderfs_mountable: bool = True
    wsl_version: str = "WSL 版本: 2.6.1.0"
    terminate_calls: list[str] = field(default_factory=list)
    shutdown_calls: int = 0
    exec_log: list[list[str]] = field(default_factory=list)
    fail_start: bool = False

    async def list_distros(self) -> list[dict[str, Any]]:
        return [dict(d) for d in self.distros]

    async def start(self, distro: str) -> None:
        if self.fail_start:
            raise RuntimeError("wsl.exe 启动失败(fake)")
        for d in self.distros:
            if d["name"] == distro:
                d["running"] = True

    async def terminate(self, distro: str) -> None:
        self.terminate_calls.append(distro)
        for d in self.distros:
            if d["name"] == distro:
                d["running"] = False

    async def close(self) -> None:
        pass

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        for d in self.distros:
            d["running"] = False

    async def exec(self, distro: str, argv: list[str]) -> tuple[int, str]:
        self.exec_log.append(list(argv))
        joined = " ".join(argv)
        if joined.startswith("uname"):
            return 0, self.uname
        if "/proc/filesystems" in joined:
            return 0, self.filesystems
        if "binderfs" in joined or "mount" in joined:
            return (0, "binder\nbinder_ctl\nbinderfs_features\n") if self.binderfs_mountable else (32, "mount: 失败")
        return 0, ""

    async def version(self) -> str:
        return self.wsl_version

    async def exec_stdin(self, distro: str, argv: list[str], data: bytes) -> tuple[int, str]:
        return await self.exec(distro, argv)

    def wslconfig_path(self) -> str:
        return self.wslconfig_file

    def read_wslconfig(self) -> str:
        return self.wslconfig_text

    def write_wslconfig(self, text: str) -> None:
        self.wslconfig_text = text

# ---------------------------------------------------------------- Hosts
@dataclass
class FakeHosts:
    text: str = "# Copyright (c) 1993-2009 Microsoft Corp.\n127.0.0.1 localhost\n"
    can_write: bool = True
    resolved: dict[str, str] = field(default_factory=dict)

    def read(self) -> str:
        return self.text

    def write(self, text: str) -> None:
        if not self.can_write:
            raise PermissionError("hosts 只读 / 被 EDR 或组策略保护")
        self.text = text

    def writable(self) -> bool:
        return self.can_write

    def resolve(self, domain: str) -> Optional[str]:
        for line in self.text.splitlines():
            parts = line.split("#", 1)[0].split()
            if len(parts) >= 2 and domain in parts[1:]:
                return parts[0]
        return self.resolved.get(domain)

# ---------------------------------------------------------------- WeChat(M3.5 骨架)
@dataclass
class FakeWeChat:
    """05 §2.4 的可编程微信。默认:已装 4.1.12.26、未运行、UI 树不可见(要走讲述人仪式)、两把钥都没取到。"""
    installed: bool = True
    path: str = "D:\\Program Files\\Tencent\\Weixin\\Weixin.exe"
    version: str = "4.1.12.26"
    data_root: str = "D:\\Program Files\\Tencent\\Saved Files"
    running_pid: Optional[int] = None
    logged_in: bool = False
    wxid: Optional[str] = None
    nickname: Optional[str] = None
    window_visible: bool = True
    window_minimized: bool = False
    window_class: Optional[str] = None       # R6-58 (at):main_window() 探测到的主窗口类名,测试可编程
    search_class: Optional[str] = None       # R6-58 (at) ②:set_main_wnd_class() 收到的搜索类名,测试可断言
    ui_visible: bool = False
    narrator_pid: Optional[int] = None
    chatlog_pid: Optional[int] = None
    chatlog_dll: Optional[str] = None
    chatlog_http_ok: bool = True
    data_key: bool = False
    img_key: bool = False
    key_error: Optional[str] = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    sessions: list[dict[str, Any]] = field(default_factory=list)
    media_blobs: dict[str, bytes] = field(default_factory=dict)
    send_ok: bool = True
    prepare_send_error: Optional[Exception] = None
    calls: list[str] = field(default_factory=list)
    # R6-118:回收判据的可编程事实(本实例副本量、临时卷空闲、进程归属)
    chatlog_mode: Optional[str] = None
    chatlog_owned: bool = True
    copy_bytes: int = 0
    copy_files: int = 0
    temp_volume: str = "C:"
    temp_free_bytes: int = 1 << 40
    sweep_failed: int = 0
    # 真机 chatlog server 每次拉起都会把消息库重新复制一遍(RCA §5 约 1.7 GB):chatlog_serve 成功时累加
    serve_copy_bytes: int = 0
    serve_copy_files: int = 0

    def locate(self) -> dict[str, Any]:
        return {"installed": self.installed, "path": self.path, "version": self.version, "data_root": self.data_root}

    async def launch(self) -> int:
        self.calls.append("launch")
        self.running_pid = self.running_pid or 5101
        return self.running_pid

    async def logout(self, *, mode: str, grace_s: int) -> str:
        self.calls.append(f"logout:{mode}")
        self.running_pid, self.logged_in, self.wxid = None, False, None
        return mode

    def main_window(self) -> dict[str, Any]:
        return {"exists": self.running_pid is not None, "visible": self.window_visible,
                "minimized": self.window_minimized, "pid": self.running_pid,
                "class_name": self.window_class if self.running_pid is not None else None}

    def set_main_wnd_class(self, class_name: str) -> None:
        self.calls.append(f"set_main_wnd_class:{class_name}")
        self.search_class = class_name

    def ui_tree_visible(self) -> bool:
        return self.ui_visible

    async def narrator_start(self) -> int:
        self.calls.append("narrator_start")
        self.narrator_pid = 5202
        return self.narrator_pid

    narrator_unkillable: bool = False     # 2026-10-10 真机:高完整性进程,普通用户 taskkill 拒绝访问 ⇒ 服务侧提权结束

    async def narrator_stop(self) -> bool:
        self.calls.append("narrator_stop")
        if self.narrator_unkillable:
            return False
        self.narrator_pid = None
        return True

    def kill_narrator_elevated(self) -> bool:
        """服务侧(提权)结束讲述人的假实现。"""
        self.calls.append("narrator_kill_elevated")
        self.narrator_pid = None
        return True

    def narrator_running(self) -> bool:
        return self.narrator_pid is not None

    def wechat_running(self) -> bool:
        return self.running_pid is not None

    async def chatlog_start(self, dll: str) -> int:
        self.calls.append(f"chatlog_start:{dll}")
        self.chatlog_pid, self.chatlog_dll = 5303, dll
        self.chatlog_mode = "key"
        return self.chatlog_pid

    async def chatlog_stop(self) -> None:
        self.calls.append("chatlog_stop")
        self.chatlog_pid = None
        self.chatlog_mode = None

    serve_fails: bool = False             # R6-91:模拟「取到钥但 chatlog server 起不来」

    async def chatlog_serve(self) -> int:
        self.calls.append("chatlog_serve")
        if self.serve_fails:
            raise RuntimeError("找不到微信消息库目录")
        self.chatlog_pid = 5304
        self.chatlog_mode = "server"
        self.copy_bytes += self.serve_copy_bytes
        self.copy_files += self.serve_copy_files
        return self.chatlog_pid

    def chatlog_status(self) -> dict[str, Any]:
        return {"running": self.chatlog_pid is not None, "http_ok": self.chatlog_http_ok, "dll": self.chatlog_dll}

    def chatlog_recycle_facts(self) -> dict[str, Any]:
        running = self.chatlog_pid is not None
        return {"running": running, "mode": self.chatlog_mode if running else None,
                "owned": running and self.chatlog_owned, "copy_bytes": self.copy_bytes,
                "copy_files": self.copy_files, "temp_volume": self.temp_volume,
                "temp_free_bytes": self.temp_free_bytes}

    def chatlog_sweep_copies(self, *, budget_s: float = 15.0) -> dict[str, Any]:
        self.calls.append("chatlog_sweep")
        if self.chatlog_pid is not None:
            return {"before_bytes": 0, "freed_bytes": 0, "deleted": 0, "failed": 0, "complete": False,
                    "skipped": "chatlog_running", "instances": 0}
        before, failed = self.copy_bytes, self.sweep_failed
        deleted = max(0, self.copy_files - failed)
        self.copy_bytes, self.copy_files = 0, failed
        return {"before_bytes": before, "freed_bytes": before, "deleted": deleted, "failed": failed,
                "complete": True, "instances": 2}

    def key_state(self) -> dict[str, Any]:
        """05 §2.4.4a 落盘判据:``data_key`` 与 ``img_key`` **同时非空**才算这一轮成功。"""
        return {"data_key": self.data_key, "img_key": self.img_key,
                "ok": bool(self.data_key and self.img_key), "dll": self.chatlog_dll, "error": self.key_error}

    def current_wxid(self) -> Optional[str]:
        return self.wxid

    async def read_messages(self, *, talker: Optional[str], since_seq: Optional[int], limit: int) -> list[dict[str, Any]]:
        out = [m for m in self.messages if (talker is None or m.get("talker") == talker)
               and (since_seq is None or int(m.get("seq", 0)) > since_seq)]
        return out[:limit]

    def prepare_send(self) -> None:
        self.calls.append("prepare_send")
        if self.prepare_send_error is not None:
            raise self.prepare_send_error
        self.window_visible = True
        self.window_minimized = False

    async def send(self, *, session_name: str, text: Optional[str], image_path: Optional[str],
                   confirm_timeout_ms: int) -> dict[str, Any]:
        self.calls.append(f"send:{session_name}")
        if not self.send_ok:
            return {"ok": False, "code": "SEND_FAILED", "ext_msg_id": None, "confirm_ms": confirm_timeout_ms}
        seq = len(self.messages) + 1
        self.messages.append({"talker": session_name, "seq": seq, "text": text, "is_self": True})
        return {"ok": True, "code": "DELIVERED", "ext_msg_id": f"{session_name}:{seq}", "confirm_ms": 1200}

    async def list_sessions(self, *, keyword: Optional[str], limit: int) -> list[dict[str, Any]]:
        out = [s for s in self.sessions if not keyword or keyword in str(s.get("name", ""))]
        return out[:limit]

    async def media(self, key: str) -> bytes:
        if key not in self.media_blobs:
            raise FileNotFoundError(key)
        return self.media_blobs[key]

    async def screenshot(self) -> bytes:
        return b"\x89PNG\r\n\x1a\nFAKE"

    async def reinstall(self, installer: str) -> dict[str, Any]:
        self.calls.append(f"reinstall:{installer}")
        return {"started": True, "installer": installer}
