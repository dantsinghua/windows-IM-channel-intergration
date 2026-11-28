from __future__ import annotations
from typing import Any, Optional


def _probe_body(status, body, reason, missing=None):
    if missing and status == 404:
        raise client.WinAgentUnavailable(*missing)
    if status != 200:
        raise client.WinAgentUnavailable(reason, f"status={status}")
    return body


class WinAgentProbes:
    async def discover(self) -> Optional[str]:
        """04 §2.6.3:「Agent 先读 `host.json`,**与默认网关不一致时以能 ping 通 `/wa/v1/ping` 的那个为准**,并记 `warn`」。

        按 :func:`base_url_candidates` 的顺序逐个探 ``/wa/v1/ping``(无鉴权、2 s),第一个通的落为 ``base_url``;
        若被采用的不是首选项,记一条 `warn` 日志(首选项与实际可达的不是同一个 = 现场大概率开了 VPN 或走了 V1 对策)。
        全都不通则保留首选项(H02 会照常报离线),下一轮再发现。``[winagent] url`` 显式配置时**不做发现**。
        """
        if self._pinned or self.cfg.url:
            return self._base_url or (self.cfg.url.rstrip("/") if self.cfg.url else None)
        cands = self.candidates()
        if not cands:
            return None
        saved = self._base_url
        for i, (source, url) in enumerate(cands):
            self._base_url = url
            try:
                pong = await self.ping()
            except Exception as e:                    # 探活本身抛了:当作这个候选不可达,继续下一个
                client.log.info("WinAgent 地址候选 %s(%s)探活异常: %r", url, source, e)
                pong = None
            self._base_url = saved
            if pong is not None:
                self._base_url, self.base_url_source = url, source
                if i > 0:
                    client.log.warning("WinAgent 地址发现:首选项 %s(%s)不可达,改用 %s(%s)——现场可能开了 VPN 或 "
                                "resolv.conf 已被 DNS 对策改写(04 §2.6.3)", cands[0][1], cands[0][0], url, source)
                return url
        self.base_url_source, self._base_url = cands[0]
        client.log.warning("WinAgent 地址发现:%d 个候选全不可达,暂用首选项 %s(%s)", len(cands), cands[0][1], cands[0][0])
        return self._base_url

    # ---- #1 ping(无鉴权,2 s)
    async def deployment_volume_probe(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        """Windows 用户上下文只读查询；不用 WSL 的 PATH、互操作或 HKCU。"""
        try:
            status, body = await self.request("POST", "/wa/v1/metrics/deployment-volumes", json=query,
                                              timeout_s=12, retry=False)
        except client.WinAgentUnavailable:
            raise ValueError("windows_volume_bridge_unavailable") from None
        if status != 200:
            error = body.get("error") if isinstance(body, dict) else None
            reason = error.get("reason") if isinstance(error, dict) else None
            allowed = {"current_distro_mapping_missing", "windows_system_root_unavailable", "windows_volume_timeout",
                       "windows_volume_command_unavailable", "windows_volume_command_failed", "windows_volume_response_invalid",
                       "user_agent_offline"}
            raise ValueError(reason if isinstance(reason, str) and reason in allowed else "windows_volume_bridge_failed")
        rows = body.get("rows") if isinstance(body, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("windows_volume_response_invalid")
        return rows

    async def ping(self) -> Optional[dict[str, Any]]:
        try:
            status, body = await self.request("GET", "/wa/v1/ping", timeout_s=client.TIMEOUT_S["ping"], retry=True, auth=False)
        except client.WinAgentUnavailable:
            return None
        return body if status == 200 else None

    # ---- #2 health(A 令牌,2 s)
    async def health(self) -> Optional[dict[str, Any]]:
        self.last_health_error = None
        self.last_health_status = None
        try:
            status, body = await self.request("GET", "/wa/v1/health", timeout_s=client.TIMEOUT_S["health"], retry=True)
        except client.WinAgentUnavailable as exc:
            self.last_health_error = exc.reason if exc.reason in {"no_token", "no_address"} else "unreachable"
            return None
        self.last_health_status = status
        if status != 200:
            self.last_health_error = {401: "unauthorized", 403: "forbidden"}.get(status, "http_error")
            return None
        if not isinstance(body, dict) or not isinstance(body.get("user_agent"), bool):
            self.last_health_error = "invalid_response"
            return None
        return body

    # ---- #4 time(A 令牌,3 s):{now_ms, tz_offset_min, last_resume_ms, w32time}
    async def time(self) -> WaTime:
        t0 = self._clock()
        status, body = await self.request("GET", "/wa/v1/time", timeout_s=client.TIMEOUT_S["time"], retry=True)
        rtt = max(0, self._clock() - t0)
        if status != 200 or not body or "now_ms" not in body:
            raise client.WinAgentUnavailable("bad_time_response", f"status={status}")
        return client.WaTime(now_ms=int(body["now_ms"]), tz_offset_min=int(body.get("tz_offset_min") or 0),
                      last_resume_ms=int(body["last_resume_ms"]) if body.get("last_resume_ms") is not None else None,
                      w32time=dict(body.get("w32time") or {}), rtt_ms=rtt)

    # ---- #15/#16 probes(A 令牌):实测采样候选的读 / 回写 / 采纳(04 §2.8.4 + §3.4;裁决 A-14~A-17)
    async def read_observed(self, *, channel: Optional[str] = None) -> tuple[list[dict[str, Any]], list[str]]:
        """``GET /wa/v1/probes?kind=observed`` → ``(observed 行, 正式 targets)``。

        行原样带 ``id``(= ``#76b`` 的 ``observed_ids`` 用的稳定 id)与派生的 ``in_config``。
        """
        path = "/wa/v1/probes?kind=observed" + (f"&channel={channel}" if channel else "")
        status, body = await self.request("GET", path, timeout_s=client.TIMEOUT_S["probes"], retry=True)
        body = _probe_body(status, body, "bad_observed_response", ("observed_endpoint_missing", "GET /wa/v1/probes?kind=observed"))
        return list((body or {}).get("observed") or []), list((body or {}).get("targets") or [])

    async def sample_probe(self, *, duration_s: float = 5.0) -> dict[str, Any]:
        """``POST /wa/v1/probe {mode:'sample'}`` —— 04 §3.4:**只返回不落库**,回 ``{sampled_at, duration_s, rows}``。"""
        status, body = await self.request("POST", "/wa/v1/probe", json={"mode": "sample", "duration_s": duration_s},
                                          timeout_s=max(5.0, duration_s + 5.0))
        return dict(_probe_body(status, body, "bad_sample_response") or {})

    async def write_observed(self, rows: list[dict[str, Any]], *, side: str = "windows") -> int:
        """``PUT /wa/v1/probes {kind:'observed', rows}`` —— 实测采样的**唯一写入口**(04 §3.4)。

        🔴 A-17:``sample`` 的行里没有 ``side``(Windows 侧只能按 PID 反推通道),由**回写方**补 —— 三侧
        (容器 / WSL / Windows)的候选必须由 Agent 聚合后**写一次**,各写各的会让 ``hits`` 被算两遍。
        """
        payload = [dict(r) if r.get("side") else dict(r, side=side) for r in rows]
        status, body = await self.request("PUT", "/wa/v1/probes", json={"kind": "observed", "rows": payload},
                                          timeout_s=client.TIMEOUT_S["probes"])
        body = _probe_body(status, body, "bad_write_observed_response")
        return int((body or {}).get("written") or 0)

    async def adopt_observed(self, observed_ids: list[int]) -> dict[str, Any]:
        """``PUT /wa/v1/probes/adopt {observed_ids}`` → ``{adopted, adopted_rows, targets, hosts_by_channel}``。

        🔴 A-14:``observed_ids`` 是**采纳后的全集**(04 §2.8.4「替换整表不追加」),``[]`` = 清空。
        """
        status, body = await self.request("PUT", "/wa/v1/probes/adopt", json={"observed_ids": list(observed_ids)},
                                          timeout_s=client.TIMEOUT_S["probes"])
        body = _probe_body(status, body, "bad_adopt_response", ("adopt_endpoint_missing", "PUT /wa/v1/probes/adopt"))
        return dict(body or {})


class FakeRoutes:
    async def __call__(self, method: str, url: str, headers: dict[str, str], body: Optional[bytes], timeout_s: float):
        path = url.split("://", 1)[-1].split("/", 1)[1] if "://" in url else url
        path = "/" + path
        self.calls.append((method, path, dict(headers), body))
        if self.offline:
            raise OSError("connection refused")
        if self.fail_next > 0:
            self.fail_next -= 1
            raise OSError("transient")
        if self.delay_s:
            await client.asyncio.sleep(self.delay_s)
        rh = {"X-WA-Version": self.version, "Content-Type": "application/json"}
        if path != "/wa/v1/ping" and headers.get("Authorization") != f"Bearer {self.token}":
            return 401, rh, b'{"ok":false,"code":"UNAUTHORIZED"}'
        data = client.json.loads(body.decode()) if body else {}
        if path == "/wa/v1/ping":
            return 200, rh, client._dumps({"agent_id": "fake", "version": self.version, "time": self._now(), "listen": ["127.0.0.1"]}).encode()
        if path == "/wa/v1/health":
            return 200, rh, client._dumps({"ok": True, "version": self.version, "api_version": "1.0", "uptime_s": 10, "user_agent": self.user_agent,
                                    # 02 §3.6 #2:modules 恒含六个键(B-2:原来只有三个,按 wslctl 做降级判断的测试会假绿)
                                    "modules": {"vault": "ok", "monitor": "ok", "netprobe": "ok", "power": "ok", "wslctl": "ok",
                                                "wechat": "enabled" if self.wechat_enabled else "disabled"},
                                    # R6-58 (ao):checks **恒八键**、没跑过的给 null(与 winagent monitor.HEALTH_CHECK_KEYS 同序)
                                    "checks": {k: None for k in ("H01", "H09", "H10", "H11", "H14", "H15", "H16", "H20")},
                                    "host": self.host}).encode()
        if path == "/wa/v1/time":
            return 200, rh, client._dumps({"now_ms": self._now(), "tz_offset_min": 480, "last_resume_ms": self.last_resume_ms,
                                    "w32time": {"source": "time.windows.com", "last_sync_ms": self._now() - 3600_000}}).encode()
        bare, _, query = path.partition("?")
        q = dict(kv.split("=", 1) for kv in query.split("&") if "=" in kv)
        if bare == "/wa/v1/probes" and method == "GET" and q.get("kind") != "observed":
            return 200, rh, client._dumps({"results": list(self.probe_results)}).encode()
        if bare == "/wa/v1/probes" and method == "GET" and q.get("kind") == "observed":
            # 04 §3.4 / 裁决 (ci):读 `probe_targets_observed`;行原样带 DDL 的 `id`,另派生 `in_config`,
            # 并**与正式目标表一起回**(`targets`)——面板要靠 `in_config` 默认只勾新增项。
            if not self.observed_supported:
                return 404, rh, b'{"ok":false,"code":"TARGET_NOT_FOUND"}'
            rows = [dict(r, in_config=self._hostport(r) in self.probe_targets) for r in self.observed]
            if q.get("channel"):
                rows = [r for r in rows if r.get("channel") == q["channel"]]
            return 200, rh, client._dumps({"observed": rows, "targets": list(self.probe_targets)}).encode()
        if bare == "/wa/v1/probes" and method == "PUT" and (data.get("kind") == "observed"):
            # 04 §3.4:实测采样的**唯一写入口**。三侧候选由 Agent 聚合后写一次,否则 `hits` 会被算两遍。
            return 200, rh, client._dumps({"written": self._write_observed(list(data.get("rows") or [])), "kind": "observed"}).encode()
        if bare == "/wa/v1/probe" and method == "POST" and data.get("mode") == "sample":
            # 04 §3.4:`sample` **只返回不落库**;行里没有 `side`(Windows 侧只能按 PID 反推通道),由回写方补(A-17)。
            return 200, rh, client._dumps({"sampled_at": self._now(), "duration_s": float(data.get("duration_s") or 5),
                                    "rows": [dict(r) for r in self.sample_rows]}).encode()
        if bare == "/wa/v1/probes/adopt" and method == "PUT":
            # 02 #76b 的 WinAgent 半:写选中行 `adopted_ms` + 更新 `settings['probe.targets']`。
            # 🔴 A-14:`observed_ids` 是**采纳后的全集**(04 §2.8.4「替换整表不追加,让用户能删旧项」),
            #    不在集合里的已采纳行取消采纳;`[]` = 清空。A-15:`adopted` = 行 id,`targets` = "host:port"。
            if not self.observed_supported:
                return 404, rh, b'{"ok":false,"code":"TARGET_NOT_FOUND"}'
            ids = [int(x) for x in (data.get("observed_ids") or [])]
            if len(set(ids)) != len(ids):
                return 400, rh, b'{"ok":false,"code":"INVALID_ARGS","error":{"reason":"duplicate_ids"}}'
            known = {int(r["id"]) for r in self.observed}
            missing = sorted(set(ids) - known)
            if missing:
                return 404, rh, client._dumps({"ok": False, "code": "TARGET_NOT_FOUND",
                                        "error": {"reason": "observed_id_not_found", "missing": missing}}).encode()
            for row in self.observed:
                rid = int(row["id"])
                if rid not in ids:
                    row["adopted_ms"] = None                       # 替换整表:掉出集合的取消采纳
                elif row.get("adopted_ms") is None:
                    row["adopted_ms"] = self._now()                # 已采纳的不刷新时刻(幂等)
            rows = [r for r in self.observed if r.get("adopted_ms") is not None]
            targets: list[str] = []
            hosts: dict[str, list[str]] = {"qidian_hosts": [], "qq_hosts": [], "wechat_hosts": []}
            for r in rows:
                hp = self._hostport(r)
                if hp not in targets:                              # 同一 host:port 可能被多个账号各采到一行
                    targets.append(hp)
                key = {"qidian": "qidian_hosts", "qq": "qq_hosts", "wechat": "wechat_hosts"}.get(r.get("channel") or "")
                if key and hp not in hosts[key]:
                    hosts[key].append(hp)
            self.probe_targets = targets
            return 200, rh, client._dumps({"adopted": [int(r["id"]) for r in rows], "adopted_rows": rows,
                                    "targets": list(targets), "hosts_by_channel": hosts}).encode()
        m = client.re.match(r"^/wa/v1/vault/(.+?)(/read|/flag)?$", path)
        if m:
            name, op = m.group(1), m.group(2)
            if op == "/read" and method == "POST":
                if "X-Trace-Id" not in headers:
                    return 400, rh, b'{"ok":false,"code":"INVALID_ARGS"}'
                # 02 §3.6 #11:读只接受 loopback / WSL 子网(B-3:假后端此前不校验,来源限制在测试里恒真)
                if not client._vault_read_source_allowed(self.client_ip):
                    return 403, rh, b'{"ok":false,"code":"FORBIDDEN","error":{"reason":"source_not_allowed"}}'
                e = self.vault.get(name)
                if e is None:
                    return 404, rh, b"{}"
                e["read_count"] = e.get("read_count", 0) + 1
                return 200, rh, client._dumps({"value": e["value"]}).encode()
            if op == "/flag" and method == "POST":
                if name in self.vault:
                    self.vault[name]["suspect"] = bool(data.get("suspect"))
                return 200, rh, b"{}"
            if method == "PUT":
                # 05 §2.2.2:单条明文上限 4 KB(B-3:假后端此前不校验)
                if len(str(data.get("value", "")).encode("utf-8")) > client.VAULT_MAX_VALUE_BYTES:
                    return 400, rh, b'{"ok":false,"code":"INVALID_ARGS","error":{"reason":"value_too_large"}}'
                old = self.vault.get(name)
                self.vault[name] = {"value": data["value"], "scope": data.get("scope"), "version": (old["version"] + 1) if old else 1}
                return 204, rh, b""
            if method == "DELETE":
                self.vault.pop(name, None)
                return 204, rh, b""
            if method == "HEAD":
                return (200 if name in self.vault else 404), rh, b""
        return 404, rh, b'{"ok":false,"code":"TARGET_NOT_FOUND"}'

    def _now(self) -> int:
        return self.now_ms if self.now_ms is not None else int(client.time.time() * 1000)

    @staticmethod
    def _hostport(row: dict[str, Any]) -> str:
        """A-16:`targets` 与 04 §2.8.4 的 `[probe] *_hosts` 同一形状 —— `"host:port"`,不带通道前缀。"""
        return f"{row.get('remote_host') or row.get('remote_ip')}:{int(row['remote_port'])}"

    def _write_observed(self, rows: list[dict[str, Any]]) -> int:
        """按 02 §3.2 的唯一索引 ``(COALESCE(account_id,''), remote_ip, remote_port, proto)`` upsert:同键**累加 hits**。

        两套列名都收(04 §3.4 的 ``ip/port/hostname/samples`` 与 02 DDL 的 ``remote_*/hits``),与 WinAgent 侧一致。
        """
        n = 0
        for raw in rows:
            ip = raw.get("remote_ip") or raw.get("ip")
            port = int(raw.get("remote_port") or raw.get("port"))
            proto = raw.get("proto") or "tcp"
            acct = raw.get("account_id")
            host = raw.get("remote_host") or raw.get("hostname")
            hits = int(raw.get("hits") or raw.get("samples") or 1)
            now = self._now()
            hit = next((r for r in self.observed if (r.get("account_id") or "") == (acct or "")
                        and r["remote_ip"] == ip and int(r["remote_port"]) == port and r.get("proto") == proto), None)
            if hit is not None:
                hit["hits"] = int(hit.get("hits") or 0) + hits
                hit["last_seen_ms"] = now
                if host:
                    hit["remote_host"] = host          # 解析不到时不要把已有域名抹掉
            else:
                self.observed.append({"id": len(self.observed) + 1, "channel": raw.get("channel"), "account_id": acct,
                                      "remote_host": host, "remote_ip": ip, "remote_port": port, "proto": proto,
                                      "side": raw.get("side") or "windows", "hits": hits,
                                      "first_seen_ms": now, "last_seen_ms": now, "adopted_ms": None})
            n += 1
        return n


from . import winagent_client as client  # Keep legacy dependency injection working in either module import order.
from .winagent_client import WaTime
