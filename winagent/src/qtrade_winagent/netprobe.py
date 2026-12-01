"""``netprobe`` 模块(**服务**;02 §2.4 / 04 §2.6 本地网络 / §2.8 连通性探测规范)。

四件事:
1. **逐级探测** ``dns → tcp → tls → http/proto``,记录到达的最深一级与 00 §8.5 九值结论(+``SKIPPED``,C-18),落 ``probe_results``。
2. **``net_state`` 判定**(04 §2.6.6 伪代码逐行实现,五值)+ 代理/VPN 识别。
3. **WSL 子网跟踪与 17610 重绑**:监听集合 = ``{127.0.0.1} ∪ {vEthernet (WSL) 当前 IPv4}``,**不绑 0.0.0.0**(00 §3);
   子网变化 ⇒ 关旧 listener → 在新地址 listen → **更新防火墙规则** → 写 ``host.json`` → 推 ``WSL_SUBNET_CHANGED``。
4. **17610 防火墙规则的唯一拥有者**:``POST /firewall/ensure``(#17)幂等建/修、``DELETE /firewall``(#45)幂等删。
   🔴 **Agent 不管防火墙**;规则名固定 ``QTrade-WinAgent-17610-from-WSL``;``Program`` 限**服务 exe**(R-14),
   会话代理 exe **不开任何入站口**、绝不出现在规则里。

**实测采样的三段职责(04 §2.8.4 落库行 + §3.4 WinAgent 端点表,C-1)**:
① WinAgent ``POST /probe {mode:'sample'}`` 只按进程名 ``netstat -ano`` 采远端连接、**返回 `{rows:[…]}` 不落库**;
② Agent 聚合三侧(容器 ``ss`` / WSL / Windows)后经 ``PUT /wa/v1/probes {kind:'observed'}`` **统一回写**
   ``probe_targets_observed`` —— 单一写入口,避免两侧各写一遍把 ``hits`` 算成两倍;
③ 用户在 ``P-ENV`` 勾选后经 Agent ``#76b PUT /settings/probe`` → 本册 ``PUT /wa/v1/probes/adopt {observed_ids}``
   写 ``adopted_ms`` 并更新 ``settings`` 的 ``probe.targets``。
🔴 **``probe_targets_observed`` 的字段集以 02 §3.2 的 DDL 为准**(04 §2.8.4/§3.3 自列的那套字段与 DDL 无交集,
见 `.omc/handoffs/winagent.md` A-1);**行的稳定 id = ``id`` 列**(整合裁决 (ch))。

``seq``(#13 ``GET /wa/v1/net``)是**单调递增的网络状态序号**(R3-5):C-03 单向化后 Agent 靠轮询它感知网络翻转,
缺了它网络翻转彻底丢失 —— 所以任何影响 ``net_state``/子网/代理/VPN 的变化都必须 ``bump_seq()``。
"""
from __future__ import annotations
import asyncio
import ipaddress
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from . import alerts as A
from .alerts import AlertBuffer
from .backends import Adapter, FirewallBackend, FirewallRuleSpec, NetBackend, ProbeBackend
from .config import NetConfig, ProbeConfig
from .db import Db
from .errors import INVALID_ARGS, TARGET_NOT_FOUND, WaError
from .ids import run_id as new_run_id
from .logfmt import get_logger
from .probe_records import ProbeRecords

log = get_logger("netprobe")

# 02 §3.2 probe_results.target CHECK(十个目标,04 §2.8.2 与基线枚举一一对应)
PROBE_TARGETS = ("apk_url", "mail_pop3", "mail_imap", "mail_smtp", "qidian_msf", "qq_servers", "wechat_servers",
                 "docker_registry", "winagent_from_wsl", "agent_from_windows")
# 04 §2.1:哪些目标由 Windows 侧探(其余归 Agent,经 #16 PUT /probes 回写)
WINDOWS_SIDE_TARGETS = ("wechat_servers", "agent_from_windows")
SIDES = ("windows", "wsl", "container")
TRIGGERS = ("install", "boot", "periodic", "net_event", "resume", "manual", "wizard")
LEVELS = ("none", "dns", "tcp", "tls", "http", "proto")
RESULTS = ("OK", "DNS_FAIL", "TCP_TIMEOUT", "TCP_REFUSED", "TLS_FAIL", "HTTP_4XX", "HTTP_5XX",
           "PROXY_REQUIRED", "BLOCKED_BY_POLICY", "SKIPPED")
NET_STATES = ("DIRECT", "SYSTEM_PROXY", "VPN_ACTIVE", "VPN_ACTIVE_WITH_PROXY", "OFFLINE")
# 02 §3.2 probe_targets_observed 的两个 CHECK
OBSERVED_CHANNELS = ("qidian", "qq", "wechat")
OBSERVED_PROTOS = ("tcp", "udp")
# #15/#16 的 kind:result = probe_results(结论);observed = probe_targets_observed(候选)
PROBE_KINDS = ("result", "observed")
# settings 键(02 §3.2 settings 的 key 前缀约定):正式探测目标 / 探测周期
SETTING_PROBE_TARGETS = "probe.targets"
SETTING_PROBE_INTERVAL = "probe.interval_s"
# 04 §2.8.4「写入配置」:按通道分成三组 *_hosts(替换整表不追加)
HOSTS_KEY_BY_CHANNEL = {"qidian": "qidian_hosts", "qq": "qq_hosts", "wechat": "wechat_hosts"}


def private_ipv4(value: Any) -> Optional[str]:
    """Accept only canonical RFC1918 IPv4 discovered from the managed guest."""
    if not isinstance(value, str):
        return None
    try:
        ip = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return None
    if any(ip in ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        return str(ip)
    return None


# lan_remote 里任何一处出现即拒:引号(含 PowerShell 认作引号的 U+2018~U+201F)、语句分隔、换行、展开、转义
_LAN_REMOTE_BAD_CHARS = frozenset("'\";\r\n$`") | frozenset(chr(c) for c in range(0x2018, 0x2020))


def lan_remote_cidrs(value: Any) -> str:
    """#17 ``lan_remote`` = 01 L766 / 04 L398 的「CIDR 白名单」→ 逗号连接的规范串(各项保持原文)。

    收单个字符串、逗号分隔字符串或字符串数组;每项须是 IPv4 地址或 IPv4 CIDR(``ipaddress`` 严格解析,主机位不得置位)。
    拒:``/0``、``0.0.0.0``、``Any``/``LocalSubnet`` 等关键字、IPv6、空值与空项、非字符串、掩码写法、含 ``_LAN_REMOTE_BAD_CHARS``。
    """
    def bad(why: str) -> WaError:
        return WaError(INVALID_ARGS, f"lan_remote 不合法:{why}", reason="bad_lan_remote")

    if isinstance(value, str):
        items: list[Any] = value.split(",")
    elif isinstance(value, list) and value:
        items = value
    else:
        raise bad("须为 CIDR 字符串或非空字符串数组")
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise bad("数组元素须为字符串")
        if any(c in _LAN_REMOTE_BAD_CHARS for c in item):
            raise bad("含引号、分号、换行、$ 或反引号")
        text = item.strip(" ")
        if not text or not text.isascii():
            raise bad("含空项或非 ASCII 字符")
        _, slash, prefix = text.partition("/")
        if slash and not prefix.isdigit():
            raise bad(f"{text} 的前缀须为 1~32 的整数")
        try:
            net = ipaddress.IPv4Network(text, strict=True)
        except ValueError:
            raise bad(f"{text} 不是 IPv4 地址或 CIDR") from None
        if net.prefixlen == 0 or net.network_address.is_unspecified:
            raise bad("不允许 /0 或 0.0.0.0(等同放行任意地址)")
        out.append(text)
    return ",".join(out)


@dataclass
class ProbeTargetSpec:
    target: str
    host: str
    port: Optional[int]
    side: str = "windows"
    tls: bool = False
    http_path: Optional[str] = None


@dataclass
class NetState:
    seq: int = 0
    net_state: str = "DIRECT"
    wsl_subnet: Optional[str] = None
    host_ip: Optional[str] = None
    agent_base_url: Optional[str] = None
    vpn_adapters: list[str] = field(default_factory=list)
    mtu: dict[str, Optional[int]] = field(default_factory=dict)
    listen: tuple[str, ...] = ("127.0.0.1",)


class NetProbe(ProbeRecords):
    def __init__(self, db: Db, net: NetBackend, firewall: FirewallBackend, probe: ProbeBackend,
                 net_cfg: NetConfig, probe_cfg: ProbeConfig, alerts: AlertBuffer, *,
                 svc_exe: str, port: int = 17610, agent_port: int = 17600,
                 guest_ip_provider: Optional[Callable[[], Awaitable[Optional[str] | dict[str, Any]]]] = None,
                 clock: Callable[[], int] = lambda: int(time.time() * 1000)):
        self._db = db
        self._net = net
        self._fw = firewall
        self._probe = probe
        self._ncfg = net_cfg
        self._pcfg = probe_cfg
        self._alerts = alerts
        self._svc_exe = svc_exe                      # 04 §2.6.3:规则 Program 限**服务 exe**(R-14)
        self._port = port
        self._agent_port = agent_port
        self._clock = clock
        self._guest_ip_provider = guest_ip_provider
        self._networking_mode: Optional[str] = None
        self.state = NetState()

    # ---------------------------------------------------------------- VPN / 代理 / net_state
    def vpn_adapters(self) -> list[Adapter]:
        """04 §2.6.5:``Status=Up`` 的非物理网卡,描述命中 ``vpn_adapter_patterns``,或有默认路由/≥/8 大段路由。"""
        out = []
        for a in self._net.adapters():
            if not a.up or not a.is_virtual:
                continue
            matches = any(p.lower() in a.description.lower() or p.lower() in a.name.lower() for p in self._ncfg.vpn_adapter_patterns)
            if matches or a.has_default_route or any(_prefix_len(p) <= 16 for p in a.route_prefixes):
                out.append(a)
        return out

    def _proxy_active(self) -> bool:
        """04 §2.6.6:**机器级/策略级**才算系统代理;仅 HKCU 的用户级 WinINET **不算**。"""
        p = self._net.proxy()
        if p.winhttp or p.pac:
            return True
        wi = p.wininet_user or {}
        return bool(wi.get("ProxyEnable") == 1 and p.policy_per_user == 0)

    async def net_state(self) -> str:
        """04 §2.6.6 判定算法(逐行照抄伪代码)。"""
        has_default_route = await asyncio.to_thread(self._net.has_default_route)
        vpn = bool(await asyncio.to_thread(self.vpn_adapters))
        proxy = await asyncio.to_thread(self._proxy_active)
        if not has_default_route:
            return "OFFLINE"
        for hp in self._ncfg.reachability_probe:
            host, _, port = hp.partition(":")
            step = await self._probe.tcp(host, int(port or 443), float(self._ncfg.reachability_timeout_s))
            if step.ok:
                break
        else:
            if not proxy:                           # 有路由但出不去 = 离线;有代理时不能这么判(直连本来就该失败)
                return "OFFLINE"
        if vpn:
            return "VPN_ACTIVE_WITH_PROXY" if proxy else "VPN_ACTIVE"
        return "SYSTEM_PROXY" if proxy else "DIRECT"

    def bump_seq(self) -> int:
        """R3-5:任何影响网络状态的变化都要递增 ``seq`` —— Agent 轮询 ``seq`` 变化才会重跑探测。"""
        self.state.seq += 1
        return self.state.seq

    async def refresh(self) -> NetState:
        """重算 ``net_state`` / VPN / 子网 / MTU;有实质变化则 ``bump_seq()`` 并推 ``NET_STATE_CHANGED``。"""
        old_state, old_subnet = self.state.net_state, self.state.wsl_subnet
        old_endpoint = self.state.agent_base_url
        ns = await self.net_state()
        wsl = await asyncio.to_thread(self._net.wsl_adapter)
        subnet = wsl_subnet_cidr(wsl) if wsl else None
        vpn_list = await asyncio.to_thread(self.vpn_adapters)
        vpns = [a.name for a in vpn_list]
        mtu = {"vpn": next((a.mtu for a in vpn_list), None), "eth0": wsl.mtu if wsl else None}
        self.state.net_state, self.state.wsl_subnet = ns, subnet
        self.state.vpn_adapters, self.state.mtu = vpns, mtu
        self.state.host_ip = wsl.ipv4 if wsl else None
        self.state.agent_base_url = await self.agent_endpoint()
        if self._networking_mode == "mirrored":
            self.state.host_ip, self.state.wsl_subnet = "127.0.0.1", None

        self._alerts.net_offline = (ns == "OFFLINE")
        if ns == "OFFLINE":
            self._alerts.firing(A.NET_OFFLINE, subject="host", evidence={"net_state": ns})
        else:
            self._alerts.resolve(A.NET_OFFLINE, subject="host")
        if ns != old_state or self.state.wsl_subnet != old_subnet or old_endpoint != self.state.agent_base_url:
            self.bump_seq()
            self._alerts.firing(A.NET_STATE_CHANGED, subject="host",
                                evidence={"net_state": ns, "changed_from": old_state, "wsl_subnet": subnet})
        return self.state

    async def agent_endpoint(self) -> Optional[str]:
        self._networking_mode = None
        if self._guest_ip_provider is not None:
            try:
                facts = await self._guest_ip_provider()
                if isinstance(facts, dict):
                    if facts.get("networking_mode") == "mirrored" and facts.get("guest_ip") == "127.0.0.1":
                        self._networking_mode = "mirrored"
                        return f"http://127.0.0.1:{self._agent_port}"
                    facts = facts.get("guest_ip")
                guest = private_ipv4(facts)
                if guest:
                    return f"http://{guest}:{self._agent_port}"
            except Exception:
                # A missing user session or stopped distro is not the host IP.
                pass
        return None

    def snapshot(self) -> dict[str, Any]:
        """#13 ``GET /wa/v1/net`` 的响应体(字段名逐字照 02 §3.6)。"""
        p = self._net.proxy()
        return {"seq": self.state.seq, "net_state": self.state.net_state,
                "proxy": {"winhttp": p.winhttp, "wininet_user": p.wininet_user, "pac": p.pac, "policy": p.policy_per_user},
                "vpn_adapters": list(self.state.vpn_adapters), "wsl_subnet": self.state.wsl_subnet,
                "host_ip": self.state.host_ip, "agent_base_url": self.state.agent_base_url, "mtu": dict(self.state.mtu)}

    # ---------------------------------------------------------------- 监听集合与重绑(H16 / WSL_SUBNET_CHANGED)
    def desired_listen(self) -> tuple[str, ...]:
        """监听集合 = ``{127.0.0.1} ∪ {vEthernet (WSL) 当前 IPv4}``;**不绑 0.0.0.0**(00 §3 / 04 §2.6.3)。

        WSL 未启动时 vEthernet 可能不存在或没地址 ⇒ 只绑 ``127.0.0.1``,等适配器事件。
        """
        if self._ncfg.listen_loopback != "127.0.0.1":
            raise ValueError("WinAgent requires an exact loopback listener")
        addrs = ["127.0.0.1"]
        if self._ncfg.listen_wsl_adapter:
            a = self._net.wsl_adapter()
            if a and private_ipv4(a.ipv4):
                addrs.append(a.ipv4)
        return tuple(addrs)

    def reconcile_listen(self, *, actual: tuple[str, ...]) -> dict[str, Any]:
        """H16:期望与实际不一致 ⇒ 告警 + 返回需要重绑的地址;子网真的变了再推 ``WSL_SUBNET_CHANGED`` + 刷防火墙。"""
        want = self.desired_listen()
        adapter = self._net.wsl_adapter()
        self.state.wsl_subnet = wsl_subnet_cidr(adapter) if adapter else None
        self.state.host_ip = adapter.ipv4 if adapter else None
        if self._networking_mode == "mirrored":
            self.state.host_ip, self.state.wsl_subnet = "127.0.0.1", None
        changed_subnet = self.state.wsl_subnet
        ok = set(want) == set(actual)
        self._alerts_check_bind(want, actual)
        result: dict[str, Any] = {"desired": list(want), "actual": list(actual), "ok": ok, "rebind": []}
        if not ok:
            result["rebind"] = [a for a in want if a not in actual]
            result["firewall"] = self.firewall_ensure()
            self.bump_seq()
            self._alerts.firing(A.WSL_SUBNET_CHANGED, subject="host",
                                evidence={"wsl_subnet": changed_subnet, "listen": list(want)})
        return result

    def _alerts_check_bind(self, want: tuple[str, ...], actual: tuple[str, ...]) -> None:
        if set(want) == set(actual):
            self._alerts.resolve(A.H16_WINAGENT_BIND_MISMATCH, subject="host")
        else:
            self._alerts.firing(A.H16_WINAGENT_BIND_MISMATCH, subject="host",
                                evidence={"expected": sorted(want), "actual": sorted(actual)})

    def host_json(self) -> dict[str, Any]:
        """04 §2.6.3 备用路径:会话代理把它写进 WSL 的 ``/run/qtrade/host.json``,Agent 首选读它。

        键名与 Agent 侧 ``winagent_client.resolve_base_url`` 认的两个键对齐(``winagent_base_url`` / ``host_ip``)。
        """
        ip = self.state.host_ip
        return {"host_ip": ip, "winagent_base_url": f"http://{ip}:{self._port}" if ip else None,
                "wsl_subnet": self.state.wsl_subnet, "seq": self.state.seq, "written_ms": self._clock()}

    # ---------------------------------------------------------------- #17 / #45 防火墙(唯一拥有者)
    def _rule_spec(self, *, lan: bool = False) -> FirewallRuleSpec:
        adapter = self._net.wsl_adapter()
        subnet = self.state.wsl_subnet or self._ncfg.wsl_subnet_fallback
        alias = adapter.name if adapter else "vEthernet (WSL)"
        return FirewallRuleSpec(name=self._ncfg.firewall_rule_winagent, program=self._svc_exe, local_port=self._port,
                                interface_alias=alias, remote_address=subnet)

    def firewall_ensure(self, *, lan: bool = False, lan_remote: Any = None) -> dict[str, Any]:
        """#17:幂等建/更新 ``QTrade-WinAgent-17610-from-WSL``;``{lan:true}`` 时另建 ``QTrade-Agent-17600-LAN``。

        返回 ``{created|updated|unchanged|blocked_by_policy, rule_name, remote_address}``(04 §2.6.3 逐字)。
        ``lan_remote`` 在动任何规则之前校验(``lan:false`` 时传了也校验);``lan:true`` 缺 ``lan_remote`` 不退回默认网段。
        """
        remote = None if lan_remote is None else lan_remote_cidrs(lan_remote)
        if lan and remote is None:
            raise WaError(INVALID_ARGS, "开局域网访问必须给 lan_remote(CIDR 白名单)", reason="bad_lan_remote")
        spec = self._rule_spec()
        result = self._fw.put_rule(spec)
        out: dict[str, Any] = {"result": result, "rule_name": spec.name, "remote_address": spec.remote_address}
        if lan and remote:
            lan_spec = FirewallRuleSpec(name=self._ncfg.firewall_rule_agent_lan, program=self._svc_exe,
                                        local_port=self._agent_port, interface_alias=spec.interface_alias,
                                        remote_address=remote)
            out["lan"] = {"result": self._fw.put_rule(lan_spec), "rule_name": lan_spec.name,
                          "remote_address": lan_spec.remote_address}
        if result == "blocked_by_policy":
            log.warning("firewall blocked by policy", extra={"op": "firewall.ensure", "code": result})
        return out

    def firewall_delete(self, *, lan: bool = False) -> dict[str, Any]:
        """#45:按固定规则名删(与 #17 成对),幂等 → ``{result:'removed|absent|blocked_by_policy'}``。"""
        out = {"result": self._fw.delete_rule(self._ncfg.firewall_rule_winagent),
               "rule_name": self._ncfg.firewall_rule_winagent}
        if lan:
            out["lan"] = {"result": self._fw.delete_rule(self._ncfg.firewall_rule_agent_lan),
                          "rule_name": self._ncfg.firewall_rule_agent_lan}
        return out

    # ---------------------------------------------------------------- #14 / #15 / #16 探测
    async def probe_one(self, spec: ProbeTargetSpec) -> dict[str, Any]:
        """逐级探测,失败即停,记录到达的最深一级(04 §2.8.1)。"""
        outcome = await self._probe_outcome(spec)
        return _row(spec, *outcome)

    async def probe_run(self, specs: list[ProbeTargetSpec], *, trigger: str, run_id: Optional[str] = None,
                        detail_prefix: str = "") -> str:
        """#14 ``POST /wa/v1/probe``:跑 **Windows 侧**目标 → ``202 {run_id}``。

        ⚠️ WinAgent **不**反向转发 WSL 侧(C-03);WSL/容器侧目标由 Agent 自跑后经 #16 ``PUT /probes`` 回写,
        或在「Agent 不可达」的安装期由本函数记 ``SKIPPED``(detail=``agent_unreachable``)。
        """
        if trigger not in TRIGGERS:
            raise WaError(INVALID_ARGS, f"trigger 必须是 {TRIGGERS} 之一", reason="bad_trigger")
        rid = run_id or new_run_id()
        rows = []
        for spec in specs:
            if spec.side != "windows":
                rows.append(_row(spec, "none", "SKIPPED", 0, (detail_prefix + "agent_unreachable")[:200]))
                continue
            rows.append(await self.probe_one(spec))
        self.write_results(rid, rows, trigger=trigger)
        return rid


def _row(spec: ProbeTargetSpec, level: str, result: str, latency_ms: int, detail: Optional[str]) -> dict[str, Any]:
    return {"target": spec.target, "side": spec.side, "host": spec.host, "port": spec.port,
            "level_reached": level, "result": result, "latency_ms": latency_ms,
            "detail": (detail or None) if detail is None else str(detail)[:200]}      # detail ≤ 200(02 §3.2 CHECK)


def _prefix_len(cidr: str) -> int:
    try:
        return ipaddress.ip_network(cidr, strict=False).prefixlen
    except ValueError:
        return 32


def wsl_subnet_cidr(a: Adapter) -> Optional[str]:
    """由 vEthernet (WSL) 的 IPv4 + 前缀长度算出子网(防火墙 ``RemoteAddress`` 用当前子网,04 §2.6.3)。"""
    if not a.ipv4 or a.prefix_length is None:
        return None
    try:
        return str(ipaddress.ip_network(f"{a.ipv4}/{a.prefix_length}", strict=False))
    except ValueError:
        return None
