"""WinAgent 客户端(02 §2.5 调用契约 / §3.6 端点 #1 ping、#2 health、#4 time、#7~#12 vault)。

- 方向只有 Agent → WinAgent(C-03);Bearer = ``/etc/qtrade/winagent.token``(0600,唯一允许落盘的密钥,C-05)。
- 地址(04 §2.6.3 结论):``[winagent] url`` 非空用它;空 = 自动,回退链 ``host_ip_hint_file``(``/run/qtrade/host.json``)
  → **eth0 默认网关** → ``/etc/resolv.conf`` nameserver(**最后兜底**:VPN/DNS 对策下它不是主机地址),端口 17610;
  首选项与实际可达不一致时由 :meth:`WinAgentClient.discover` 按 ``/wa/v1/ping`` 择优并记 ``warn``。
- 超时(§2.5 表):ping/health 2 s;vault 3 s;time/metrics/alerts/net 3 s;通用 ``[winagent] timeout_ms``。
- 重试:只读类 1 次;写类(vault put/delete、wechat send、wsl 启停)**不重试**。
- 每个响应带 ``X-WA-Version``;主版本不一致只告警不拒绝(§2.5「版本」)。
- 传输层可注入(``transport(method, url, headers, body, timeout_s) -> (status, headers, body_bytes)``),默认 ``urllib``(标准库,放线程池)。
"""
from __future__ import annotations
import asyncio
import ipaddress
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from .config import WinAgentConfig
from .api.auth import address_in_networks

log = logging.getLogger("qtrade.winagent")

WA_PORT = 17610
Transport = Callable[[str, str, dict[str, str], Optional[bytes], float], Awaitable[tuple[int, dict[str, str], bytes]]]

VAULT_MAX_VALUE_BYTES = 4096          # 05 §2.2.2:Vault 单条明文上限 4 KB
#: 02 §3.6 #11:`POST /wa/v1/vault/<name>/read` 只接受 loopback 与 WSL 子网(WSL2 NAT 默认 172.16/12)
VAULT_READ_SOURCES = ("127.0.0.1", "::1", "172.16.0.0/12")

TIMEOUT_S = {"ping": 2.0, "health": 2.0, "time": 3.0, "vault": 3.0, "metrics": 3.0, "alerts": 3.0, "net": 3.0, "wsl": 30.0, "probes": 3.0}


def _vault_read_source_allowed(client_ip: Optional[str], sources: tuple[str, ...] = VAULT_READ_SOURCES) -> bool:
    """02 §3.6 #11 的来源白名单判定(loopback / WSL 子网);``client_ip=None`` 视作本机直连。"""
    import ipaddress
    return not client_ip or address_in_networks(ipaddress, client_ip, sources)


class WinAgentUnavailable(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass
class WaTime:
    now_ms: int
    tz_offset_min: int
    last_resume_ms: Optional[int]
    w32time: dict[str, Any]
    rtt_ms: int


def read_token(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8-sig") as f:
            raw = f.read(4097)
        if len(raw) > 4096:
            return None
        return raw.strip() or None
    except (OSError, UnicodeError):
        return None


def default_gateway(*, route_file: str = "/proc/net/route") -> Optional[str]:
    """04 §2.6.3「主机 IP 的发现」的结论口径:**eth0 默认网关**(`ip -4 route show default` 的 `via`)。

    这里读 ``/proc/net/route``(`ip` 命令的同一份内核数据,不 fork 子进程、容器里也一定在):
    取 ``Destination==00000000`` 的那一行,``Gateway`` 列是**小端 hex 的 IPv4**。
    路由表里有多条默认路由时按 ``Metric`` 最小的那条(与 `ip route show default` 的选路一致)。

    可注入:调用方传 ``route_file``(测试用临时文件),或直接给 ``resolve_base_url(gateway=…)`` 传一个函数。
    """
    best: Optional[tuple[int, str]] = None
    try:
        with open(route_file, encoding="utf-8") as f:
            next(f, None)                                   # 表头
            for line in f:
                cols = line.split()
                if len(cols) < 8 or cols[1] != "00000000" or cols[2] == "00000000":
                    continue
                try:
                    raw = int(cols[2], 16)
                    metric = int(cols[6])
                except ValueError:
                    continue
                ip = ".".join(str((raw >> (8 * i)) & 0xFF) for i in range(4))   # 小端 hex → 点分十进制
                if best is None or metric < best[0]:
                    best = (metric, ip)
    except OSError:
        return None
    return best[1] if best else None


def _resolv_nameserver(resolv_conf: str) -> Optional[str]:
    try:
        with open(resolv_conf, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*nameserver\s+(\S+)", line)
                if m:
                    return m.group(1)
    except OSError:
        return None
    return None


def _host_hint(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            hint = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(hint, dict):
        return None
    if hint.get("winagent_base_url"):
        return str(hint["winagent_base_url"]).rstrip("/")
    if hint.get("host_ip"):
        return f"http://{hint['host_ip']}:{WA_PORT}"
    return None


#: 自动发现的候选只许落在这些本机/内网段(e2e-rootfs-2 O-2):WinAgent 只监听 ``127.0.0.1`` 与 vEthernet (WSL) 的 IPv4
#: (04 §2.6.3「监听集合」;WSL 子网取不到时退化 ``172.16.0.0/12``)。请求带 ``Authorization: Bearer`` 且是明文 HTTP,
#: 候选若是公网地址(如被改写的 resolv.conf 里的公网 DNS)就等于把 WinAgent 令牌发到公网。
_LOCAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",   # 回环 / RFC1918 / 链路本地
    "::1/128", "fe80::/10"))
_warned_rejected: set[tuple[str, str]] = set()


def _is_local_url(url: str) -> bool:
    """``url`` 的主机是 IP 字面量且落在 :data:`_LOCAL_NETS` 里才算数;主机名一律不收(不为此做 DNS 解析)。"""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        ip = ipaddress.ip_address(parts.hostname.split("%", 1)[0])
    except ValueError:
        return False
    return any(ip in n for n in _LOCAL_NETS)


def wsl_networking_mode() -> Optional[str]:
    """Read the local WSL runtime mode; never infer mirrored from a LAN route."""
    try:
        result = subprocess.run(["/usr/bin/wslinfo", "--networking-mode"],
                                capture_output=True, text=True, timeout=2, check=False)
        mode = result.stdout.strip().lower() if result.returncode == 0 else ""
        return mode if mode in ("nat", "mirrored", "virtioproxy", "none") else None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def base_url_candidates(cfg: WinAgentConfig, *, resolv_conf: str = "/etc/resolv.conf",
                        gateway: Optional[Callable[[], Optional[str]]] = None,
                        networking_mode: Optional[Callable[[], Optional[str]]] = None) -> list[tuple[str, str]]:
    """按优先级给出 ``[(来源, base_url), …]``(去重、保序)。来源 ∈ ``url|host_json|gateway|resolv_conf``。

    🔴 顺序依据 **04 §2.6.3**(网络册是这条结论的 owner)与 **02 §7.1 `[winagent] url` 注**(「空=自动:先
    `host_ip_hint_file`,再默认网关」),即 ``url → host.json → 默认网关 → resolv.conf``。
    04 §2.6.3 逐条论证了 ``resolv.conf`` 的 ``nameserver`` **不可靠**(①公司 VPN 改写 Windows DNS;
    ②§2.6.5 的 DNS 对策会主动 `generateResolvConf=false` 并写公司 DNS),故它**降为最后兜底**。
    (02 §2.5 的表格把两者并列写成「resolv.conf nameserver 或 ip route」且未排序,见 rulings R6-58 (bp)。)
    """
    out: list[tuple[str, str]] = []

    def add(source: str, url: Optional[str]) -> None:
        if not url:
            return
        if not _is_local_url(url):                           # O-2:非回环/私网/链路本地 ⇒ 丢弃,不探活、不发令牌
            host = urllib.parse.urlsplit(url).hostname or "?"
            if (source, host) not in _warned_rejected:
                _warned_rejected.add((source, host))
                log.warning("WinAgent 地址发现:丢弃候选 %s(来源 %s)——不在回环/私网/链路本地段,"
                            "不会向它发送任何请求(04 §2.6.3)", host, source)
            return
        if url not in {u for _s, u in out}:
            out.append((source, url))

    if cfg.url:
        return [("url", cfg.url.rstrip("/"))]                # 显式配置就是唯一答案,不再自动发现
    if (networking_mode or wsl_networking_mode)() == "mirrored":
        # A mirrored default gateway/DNS belongs to the LAN, not the Windows host.
        return [("wslinfo", f"http://127.0.0.1:{WA_PORT}")]
    add("host_json", _host_hint(cfg.host_ip_hint_file))
    gw = (gateway or default_gateway)()
    add("gateway", f"http://{gw}:{WA_PORT}" if gw else None)
    ns = _resolv_nameserver(resolv_conf)
    add("resolv_conf", f"http://{ns}:{WA_PORT}" if ns else None)
    return out


def resolve_base_url(cfg: WinAgentConfig, *, resolv_conf: str = "/etc/resolv.conf",
                     gateway: Optional[Callable[[], Optional[str]]] = None) -> Optional[str]:
    """回退链首选项:``url`` → ``host.json`` → **默认网关** → ``resolv.conf`` nameserver(04 §2.6.3)。

    「`host.json` 与默认网关不一致时以**能 ping 通 `/wa/v1/ping` 的那个**为准并记 `warn`」这一步是异步的,
    在 :meth:`WinAgentClient.discover` 里做(本函数只给同步的首选项,保持纯函数可测)。
    """
    c = base_url_candidates(cfg, resolv_conf=resolv_conf, gateway=gateway)
    return c[0][1] if c else None


async def urllib_transport(method: str, url: str, headers: dict[str, str], body: Optional[bytes], timeout_s: float) -> tuple[int, dict[str, str], bytes]:
    def go() -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:      # noqa: S310(内网固定地址)
                return resp.status, {k: v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, {k: v for k, v in e.headers.items()}, e.read()
    return await asyncio.to_thread(go)


from .winagent_endpoints import FakeRoutes, WinAgentProbes


class WinAgentClient(WinAgentProbes):
    def __init__(self, cfg: WinAgentConfig, *, transport: Optional[Transport] = None, base_url: Optional[str] = None,
                 token: Optional[str] = None, clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 gateway: Optional[Callable[[], Optional[str]]] = None, resolv_conf: str = "/etc/resolv.conf"):
        self.cfg = cfg
        self._transport = transport or urllib_transport
        self._base_url = base_url
        self._pinned = base_url is not None          # 显式给了地址(测试/[winagent] url)⇒ discover 不改它
        self._token = token
        self._clock = clock
        self._gateway = gateway
        self._resolv_conf = resolv_conf
        self.base_url_source: Optional[str] = "explicit" if base_url is not None else None
        self.last_version: Optional[str] = None
        self.last_error: Optional[str] = None
        # Health diagnostics are independent of concurrent ping/time requests.
        self.last_health_error: Optional[str] = None
        self.last_health_status: Optional[int] = None

    @property
    def base_url(self) -> Optional[str]:
        if self._base_url is None and (candidates := self.candidates()):
            self.base_url_source, self._base_url = candidates[0]
        return self._base_url

    def candidates(self) -> list[tuple[str, str]]:
        return base_url_candidates(self.cfg, resolv_conf=self._resolv_conf, gateway=self._gateway)

    def forget_base_url(self) -> None:
        """04 §2.6.3 末:「Agent 缓存主机 IP,**H02 失败时重新发现**(子网可能变了)」。"""
        if not self._pinned and not self.cfg.url:
            self._base_url = None
            self.base_url_source = None

    def token(self) -> Optional[str]:
        # An explicitly injected credential is immutable. File credentials are
        # bounded reads so atomic rebinding is observed without a process restart.
        return self._token if self._token is not None else read_token(self.cfg.token_file)

    async def request(self, method: str, path: str, *, json: Optional[dict[str, Any]] = None, timeout_s: Optional[float] = None,
                      retry: bool = False, auth: bool = True, headers: Optional[dict[str, str]] = None,
                      raw: bool = False) -> Any:
        """``raw=False``(缺省)回 ``(status, parsed_json | None)``;``raw=True`` 回 ``(status, headers, body_bytes)``。

        ``raw=True`` 供二进制端点(#40 ``wechat/media``、#42 ``wechat/screenshot``)用 —— 它们的响应体不是 JSON,
        解析会丢字节。其余语义(地址/令牌/超时/重试/版本头)两种模式完全一致。"""
        base = self.base_url
        if not base:
            raise WinAgentUnavailable("no_address")
        hdrs = {"Accept": "application/json", **(headers or {})}
        body: Optional[bytes] = None
        if json is not None:
            body = _dumps(json).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if auth:
            tok = self.token()
            if not tok:
                raise WinAgentUnavailable("no_token", self.cfg.token_file)
            hdrs["Authorization"] = f"Bearer {tok}"
        t = timeout_s if timeout_s is not None else self.cfg.timeout_ms / 1000
        attempts = 2 if retry else 1            # 只读类 1 次重试;写类不重试(02 §2.5)
        last: Optional[Exception] = None
        for _ in range(attempts):
            try:
                status, rh, body_bytes = await asyncio.wait_for(self._transport(method, base + path, hdrs, body, t), timeout=t + 0.5)
            except (asyncio.TimeoutError, OSError, urllib.error.URLError) as e:
                last = e
                continue
            ver = rh.get("X-WA-Version") or rh.get("x-wa-version")
            if ver:
                self.last_version = ver
            self.last_error = None
            if raw:
                return status, rh, body_bytes            # 二进制端点:原样回字节,不做 JSON 解析
            parsed: Optional[dict[str, Any]] = None
            if body_bytes:
                try:
                    parsed = _loads(body_bytes.decode("utf-8"))
                except ValueError:
                    parsed = None
            return status, parsed
        self.last_error = repr(last)
        raise WinAgentUnavailable("unreachable", repr(last))


def _dumps(o: Any) -> str:
    return json.dumps(o, ensure_ascii=False)


def _loads(s: str) -> Any:
    return json.loads(s)


class FakeWinAgent(FakeRoutes):
    """可编程 WinAgent(传输层级假实现):``routes[(method, path)] = handler(headers, body) -> (status, headers, body_dict)``;
    ``offline=True`` 抛 OSError;``calls`` 记录每次请求;``delay_s`` 模拟慢响应(触发超时)。"""

    def __init__(self, *, token: str = "wa-token", version: str = "1.0.0"):
        self.token = token
        self.version = version
        self.offline = False
        self.delay_s = 0.0
        self.calls: list[tuple[str, str, dict[str, str], Optional[bytes]]] = []
        self.now_ms: Optional[int] = None            # None = 用真实时钟
        self.last_resume_ms: Optional[int] = None
        self.user_agent = True
        self.wechat_enabled = False
        self.host = {"total_mb": 16384, "available_mb": 6100, "wsl_vm_mb": 11264, "wechat_mb": 0, "chatlog_mb": 0}
        self.vault: dict[str, dict[str, Any]] = {}
        self.client_ip: Optional[str] = None         # B-3:#11 的来源校验;None = 本机直连(测试默认放行)
        # C-1 实测采样(02 §3.2 `probe_targets_observed`)与采纳登记(`settings.probe.targets`)的假表。
        # ⚠️ `observed_supported=False` 时 `GET /wa/v1/probes?kind=observed` 与 `PUT /wa/v1/probes/adopt`
        #    回 404 —— 用来复现「WinAgent 还没补这两个端点」的现状(rulings (ci))。
        self.observed_supported = True
        self.observed: list[dict[str, Any]] = []     # 行形态逐字照 02 §3.2 DDL(稳定 id = `id` 列)
        self.probe_targets: list[str] = []           # `settings['probe.targets']`,元素 = "host:port"(A-16)
        self.sample_rows: list[dict[str, Any]] = []  # `POST /probe {mode:'sample'}` 要回的行(04 §3.4:只回不落库)
        self.probe_results: list[dict[str, Any]] = []   # #15 `GET /wa/v1/probes?run_id=|latest=1` 读 `probe_results`
        self.fail_next: int = 0                      # 接下来 N 次请求直接 OSError(测重试)
