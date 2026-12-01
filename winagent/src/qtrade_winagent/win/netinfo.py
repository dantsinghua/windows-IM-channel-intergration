"""``WinNet`` —— 适配器 / 路由 / 代理识别(04 §2.6.1、§2.6.3、§2.6.4)。

- **WSL 网卡查找规则**:Hyper-V 描述基名允许数字编号后缀,优先唯一的 ``vEthernet (WSL`` 名称。
  无命名匹配时仅采用 IPv4 属于 172.16.0.0/12 的唯一 Hyper-V 网卡;歧义时不猜测。
- **代理四来源**:WinHTTP(机器级)、WinINET(用户级,经 ``WTSQueryUserToken`` 拿活动会话 SID 读 **HKU**——
  🔴 此绕法**只用于读用户级注册表**,C-02;不用它去跑任何进程)、PAC/WPAD、策略 ``ProxySettingsPerUser``。
"""
from __future__ import annotations
import ipaddress
import json
import re
import threading
import time
from typing import Any, Optional

from ..backends import Adapter, ProxyInfo
from . import require_windows, run_text
from .session_facts import lookup_account_sid, machine_policy_int

PS = ["powershell", "-NoProfile", "-NonInteractive", "-Command"]
WSL_DESC = "Hyper-V Virtual Ethernet Adapter"
WSL_NAME_PREFIX = "vEthernet (WSL"
WSL_FALLBACK_NET = "172.16.0.0/12"
ADAPTER_SAMPLE_TTL_S = 5.0
ADAPTER_SAMPLE = """& {
    $ErrorActionPreference = 'Stop'
    [pscustomobject]@{
        adapters = @(Get-NetAdapter | Select-Object Name,InterfaceDescription,Status,ifIndex)
        ips = @(Get-NetIPAddress -AddressFamily IPv4 | Select-Object ifIndex,IPAddress,PrefixLength)
        mtus = @(Get-NetIPInterface -AddressFamily IPv4 | Select-Object ifIndex,NlMtu)
        routes = @(Get-NetRoute -AddressFamily IPv4 | Select-Object ifIndex,DestinationPrefix)
    }
}"""


def _ps_json(script: str, timeout: int = 15) -> Any:
    out = run_text(PS + [script + " | ConvertTo-Json -Depth 4 -Compress"], timeout=timeout).stdout.strip()
    data = json.loads(out) if out else []
    return data if isinstance(data, list) else [data]


class WinNet:
    def __init__(self):
        self._adapter_lock = threading.Lock()
        self._adapter_cache: tuple[Adapter, ...] = ()
        self._adapter_expiry = 0.0

    def adapters(self) -> list[Adapter]:
        require_windows("Get-NetAdapter")
        with self._adapter_lock:
            if time.monotonic() >= self._adapter_expiry:
                self._adapter_cache = tuple(self._sample_adapters())
                self._adapter_expiry = time.monotonic() + ADAPTER_SAMPLE_TTL_S
            return list(self._adapter_cache)

    @staticmethod
    def _sample_adapters() -> list[Adapter]:
        snapshot, = _ps_json(ADAPTER_SAMPLE)
        ips = {r["ifIndex"]: r for r in snapshot["ips"]}
        mtus = {r["ifIndex"]: r.get("NlMtu") for r in snapshot["mtus"]}
        routes: dict[int, list[str]] = {}
        for r in snapshot["routes"]:
            routes.setdefault(r["ifIndex"], []).append(r["DestinationPrefix"])
        out: list[Adapter] = []
        for r in snapshot["adapters"]:
            idx = r["ifIndex"]
            ip = ips.get(idx, {})
            prefixes = tuple(routes.get(idx, ()))
            out.append(Adapter(name=r["Name"], description=r.get("InterfaceDescription") or "",
                               up=str(r.get("Status")) == "Up", ipv4=ip.get("IPAddress"),
                               prefix_length=ip.get("PrefixLength"), mtu=mtus.get(idx),
                               is_virtual="Virtual" in (r.get("InterfaceDescription") or "")
                               or "Tunnel" in (r.get("InterfaceDescription") or ""),
                               has_default_route="0.0.0.0/0" in prefixes, route_prefixes=prefixes))
        return out

    def wsl_adapter(self) -> Optional[Adapter]:
        items = [a for a in self.adapters() if a.up and
                 re.fullmatch(re.escape(WSL_DESC) + r"(?: #[0-9]+)?", a.description)]
        managed = [a for a in items if a.name.startswith(WSL_NAME_PREFIX)]
        if managed:
            return managed[0] if len(managed) == 1 else None
        net = ipaddress.ip_network(WSL_FALLBACK_NET)
        fallback = []
        for a in items:                                       # 无命名匹配时仅接受唯一候选。
            if a.ipv4:
                try:
                    if ipaddress.ip_address(a.ipv4) in net:
                        fallback.append(a)
                except ValueError:
                    continue
        return fallback[0] if len(fallback) == 1 else None

    def proxy(self) -> ProxyInfo:
        require_windows("代理识别")
        winhttp = None
        out = run_text(["netsh", "winhttp", "show", "proxy"], timeout=10).stdout or ""
        for line in out.splitlines():
            if ":" in line and ("Proxy Server" in line or "代理服务器" in line):
                v = line.split(":", 1)[1].strip()
                winhttp = v if v and "direct" not in v.lower() and "(none)" not in v.lower() else None
        user = {}
        import winreg
        try:
            import win32ts
            s = win32ts.WTSGetActiveConsoleSessionId()
            user_name = win32ts.WTSQuerySessionInformation(None, s, win32ts.WTSUserName)
            sid = lookup_account_sid(user_name)
        except Exception:
            sid = None
        if sid:
            try:
                with winreg.OpenKey(winreg.HKEY_USERS,
                                    rf"{sid}\Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
                    for name in ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL"):
                        try:
                            user[name] = winreg.QueryValueEx(k, name)[0]
                        except OSError:
                            pass
            except OSError:
                pass
        pac = user.get("AutoConfigURL") or None
        policy = machine_policy_int(winreg, r"SOFTWARE\Policies\Microsoft\Windows\CurrentVersion\Internet Settings",
                                    "ProxySettingsPerUser")
        return ProxyInfo(winhttp=winhttp, wininet_user=user, pac=pac, policy_per_user=policy)

    def has_default_route(self) -> bool:
        return any(a.up and a.has_default_route for a in self.adapters())
