from __future__ import annotations
from typing import Any, Optional

from .db import filtered_rows


def _host_port(row: dict[str, Any]) -> str:
    return f"{row['remote_host'] or row['remote_ip']}:{int(row['remote_port'])}"


class ProbeRecords:
    async def _probe_outcome(self, spec) -> tuple[str, str, int, Optional[str]]:
        def stages():
            yield "dns", "DNS_FAIL", self._probe.dns(spec.host, float(self._pcfg.dns_timeout_s))
            if spec.port is not None:
                yield "tcp", "TCP_TIMEOUT", self._probe.tcp(spec.host, spec.port, float(self._pcfg.tcp_timeout_s))
            if spec.tls:
                yield "tls", "TLS_FAIL", self._probe.tls(spec.host, spec.port or 443, float(self._pcfg.tls_timeout_s))
            if spec.http_path:
                url = f"{'https' if spec.tls else 'http'}://{spec.host}:{spec.port}{spec.http_path}"
                yield "http", "HTTP_5XX", self._probe.http("GET", url, float(self._pcfg.http_timeout_s))

        level, latency = "none", 0
        for stage, failure, request in stages():
            step = await request
            latency += step.latency_ms
            if not step.ok:
                return level, step.result or failure, latency, step.detail
            level = stage
        return level, "OK", latency, None

    def write_results(self, run_id: str, rows: list[dict[str, Any]], *, trigger: str) -> int:
        """落 ``probe_results``;#16 ``PUT /wa/v1/probes``(Agent 回写 WSL/容器侧)也走本函数。"""
        from . import netprobe as contract
        now = self._clock()
        ns = self.state.net_state
        n = 0
        with self._db.tx() as con:
            for r in rows:
                if r["target"] not in contract.PROBE_TARGETS or r["side"] not in contract.SIDES or r["result"] not in contract.RESULTS \
                        or r["level_reached"] not in contract.LEVELS:
                    raise contract.WaError(contract.INVALID_ARGS, f"探测结果字段不在枚举内:{r}", reason="bad_enum")
                con.execute(
                    "INSERT INTO probe_results(run_id, ts_ms, trigger, target, side, host, port, level_reached, result, "
                    "latency_ms, net_state, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, r.get("ts_ms") or now, trigger, r["target"], r["side"], r["host"], r.get("port"),
                     r["level_reached"], r["result"], r.get("latency_ms"), ns, (r.get("detail") or None)))
                n += 1
        return n

    def read_results(self, *, run_id: Optional[str] = None, latest: bool = False) -> list[dict[str, Any]]:
        """#15 ``GET /wa/v1/probes?run_id=`` 或 ``?latest=1``。"""
        if run_id:
            return self._db.query("SELECT * FROM probe_results WHERE run_id=? ORDER BY id", (run_id,))
        if latest:
            row = self._db.one("SELECT run_id FROM probe_results ORDER BY ts_ms DESC, id DESC LIMIT 1")
            return self._db.query("SELECT * FROM probe_results WHERE run_id=? ORDER BY id", (row["run_id"],)) if row else []
        return self._db.query("SELECT * FROM probe_results ORDER BY ts_ms DESC LIMIT 200")

    # ---------------------------------------------------------------- C-1 实测采样(04 §2.8.4 / §3.4)
    async def sample_connections(self, *, pid_names: tuple[str, ...], duration_s: Optional[int] = None) -> dict[str, Any]:
        """``POST /wa/v1/probe {mode:'sample', pid_names:[…], duration_s}``:Windows 侧按进程名采远端连接。

        返回 ``{rows:[{pid_name, ip, port, samples, hostname?, resolved_by}]}`` —— **不落库**(04 §3.4 逐字):
        落库由 Agent 聚合三侧后经 ``PUT /wa/v1/probes {kind:'observed'}`` 一次写入,
        两侧各写一遍会把 ``hits`` 算成两倍。
        **只记 IP:port 与域名,不记任何载荷**(04 §2.8.4「安全」);``sample`` 不产生 ``probe_result``(§2.8.5)。
        """
        dur = min(int(duration_s or self._pcfg.sample_duration_s), 30)     # 上限 30
        conns = await self._probe.connections(pid_names, dur)
        rows = [{"pid_name": c.get("pid_name"), "ip": c["ip"], "port": int(c["port"]),
                 "samples": int(c.get("samples") or 1), "hostname": c.get("hostname"),
                 "resolved_by": c.get("resolved_by") or ("cache" if c.get("hostname") else "none"),
                 "channel": c.get("channel"), "account_id": c.get("account_id"), "proto": c.get("proto", "tcp")}
                for c in conns]
        return {"sampled_at": self._clock(), "duration_s": dur, "rows": rows}

    # ---------------------------------------------------------------- #16 PUT /probes {kind:'observed'}
    def write_observed(self, rows: list[dict[str, Any]]) -> int:
        """Agent 回写实测采样候选(04 §3.4 ``PUT /probes {kind:"observed", rows}``)。

        按 02 §3.2 的唯一索引 ``(COALESCE(account_id,''), remote_ip, remote_port, proto)`` upsert:
        新行写 ``first_seen_ms``,老行推 ``last_seen_ms`` 并 ``hits += samples``;
        ``remote_host`` 只在新值非空时覆盖(域名会变解析,采不到时不要把已有的抹掉)。
        **``adopted_ms`` 不在本入口写** —— 采纳是 ``adopt()`` 的事。
        """
        from . import netprobe as contract
        now = self._clock()
        n = 0
        with self._db.tx() as con:
            for r in rows:
                ch = r.get("channel")
                proto = str(r.get("proto") or "tcp")
                side = str(r.get("side") or "windows")
                if ch is not None and ch not in contract.OBSERVED_CHANNELS:
                    raise contract.WaError(contract.INVALID_ARGS, f"channel 必须是 {contract.OBSERVED_CHANNELS} 之一或 null", reason="bad_enum")
                if proto not in contract.OBSERVED_PROTOS or side not in contract.SIDES:
                    raise contract.WaError(contract.INVALID_ARGS, "proto/side 不在 02 §3.2 的 CHECK 枚举内", reason="bad_enum")
                ip = r.get("remote_ip") or r.get("ip")
                port = r.get("remote_port") if r.get("remote_port") is not None else r.get("port")
                if not ip or port is None:
                    raise contract.WaError(contract.INVALID_ARGS, "每行必须带 remote_ip/ip 与 remote_port/port", reason="missing_field")
                host = r.get("remote_host") or r.get("hostname")
                hits = int(r.get("hits") or r.get("samples") or 1)
                con.execute(
                    "INSERT INTO probe_targets_observed(account_id, channel, remote_host, remote_ip, remote_port, proto, "
                    "side, first_seen_ms, last_seen_ms, hits) VALUES (?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(COALESCE(account_id,''), remote_ip, remote_port, proto) DO UPDATE SET "
                    "last_seen_ms=excluded.last_seen_ms, hits=probe_targets_observed.hits+excluded.hits, "
                    "channel=COALESCE(excluded.channel, probe_targets_observed.channel), "
                    "side=excluded.side, "
                    "remote_host=COALESCE(excluded.remote_host, probe_targets_observed.remote_host)",
                    (r.get("account_id"), ch, host, str(ip), int(port), proto, side, now, now, hits))
                n += 1
        return n

    # ---------------------------------------------------------------- #15 GET /probes?kind=observed
    def read_observed(self, *, since: Optional[int] = None, limit: int = 200, channel: Optional[str] = None,
                      adopted: Optional[bool] = None) -> list[dict[str, Any]]:
        """读 ``probe_targets_observed``(``P-ENV`` 实测采样面板与「有 N 个新候选」角标)。

        行**原样带 ``id``** —— 它就是 ``#76b`` 的 ``observed_ids`` 用的稳定 id(整合裁决 (ch));
        另派生 ``in_config``(= 该行是否已在 ``settings.probe.targets`` 里),04 §2.8.4 的返回体要它来默认只勾新增项。
        """
        filters = ((since is not None, "last_seen_ms >= ?", since),
                   (bool(channel), "channel = ?", channel),
                   (adopted is True, "adopted_ms IS NOT NULL"),
                   (adopted is False, "adopted_ms IS NULL"))
        rows = filtered_rows(self._db, "SELECT * FROM probe_targets_observed WHERE 1=1", filters,
                             "last_seen_ms DESC, id DESC", limit=max(1, min(int(limit), 2000)))
        in_config = set(self.probe_targets())
        for r in rows:
            r["in_config"] = _host_port(r) in in_config
        return rows

    # ---------------------------------------------------------------- PUT /probes/adopt(#76b 的 WinAgent 半)
    def probe_targets(self) -> list[str]:
        """``settings['probe.targets']`` —— 正式探测目标(02 §3.2 settings 键注释)。没采纳过就是空表。

        元素格式 **``"host:port"``**,与 04 §2.8.4 写进 ``[probe] *_hosts`` 的元素格式一致
        (那边逐字是 ``["msfxg.3g.qq.com:8080", …]``),这样 ``targets`` 与配置项之间不用再翻译一层。
        """
        from . import netprobe as contract
        return list(self._db.get_setting(contract.SETTING_PROBE_TARGETS) or [])

    def adopt(self, observed_ids: list[int], *, actor: str = "agent") -> dict[str, Any]:
        """把选中的实测采样行采纳为正式探测目标(02 #76b 的 WinAgent 半;签名按整合裁决 (ci))。

        语义(04 §2.8.4「写入配置」逐字「**替换整表不追加**,让用户能删旧项」):
        ``observed_ids`` 是**采纳后的全集**,不是增量 —— 不在里面的已采纳行会被**取消采纳**(``adopted_ms`` 置回 NULL)。
        返回 ``{adopted:[行 id…], adopted_rows:[…], targets:["host:port"…], hosts_by_channel:{*_hosts}}``;
        ``adopted``/``targets`` 两个键的形状对齐 02 #76b 的 ``{adopted:[…], targets:[…]}``,
        ``adopted_rows``/``hosts_by_channel`` 是附加的便利键(前者给面板渲染,后者是 04 §2.8.4 的 ``*_hosts`` 形状)。
        **「写入后立即按新表跑一轮 `probe(trigger=manual)`」是 Agent 侧 `#76b` 的编排,不在本端点里做**
        (本端点只负责 winagent.db 这一半,保持幂等可重试)。
        """
        from . import netprobe as contract
        ids = [int(i) for i in observed_ids]
        if len(set(ids)) != len(ids):
            raise contract.WaError(contract.INVALID_ARGS, "observed_ids 有重复", reason="duplicate_ids")
        placeholders = ",".join("?" * len(ids))
        found = self._db.query(f"SELECT * FROM probe_targets_observed WHERE id IN ({placeholders})", tuple(ids)) if ids else []
        missing = sorted(set(ids) - {int(r["id"]) for r in found})
        if missing:
            raise contract.WaError(contract.TARGET_NOT_FOUND, f"observed_ids 里有不存在的行:{missing}", reason="observed_id_not_found")
        now = self._clock()
        with self._db.tx() as con:
            # ① 不在本次集合里的已采纳行 → 取消采纳(替换整表不追加)
            if ids:
                con.execute("UPDATE probe_targets_observed SET adopted_ms=NULL "
                            f"WHERE adopted_ms IS NOT NULL AND id NOT IN ({placeholders})", tuple(ids))
            else:
                con.execute("UPDATE probe_targets_observed SET adopted_ms=NULL WHERE adopted_ms IS NOT NULL")
            # ② 本次集合里未采纳的 → 写 adopted_ms(已采纳的不刷新时刻,和 error_since_ms 同款幂等护栏)
            for i in ids:
                con.execute("UPDATE probe_targets_observed SET adopted_ms=? WHERE id=? AND adopted_ms IS NULL", (now, i))
        rows = self._db.query(
            "SELECT * FROM probe_targets_observed WHERE adopted_ms IS NOT NULL ORDER BY id") if ids else []
        targets: list[str] = []
        hosts: dict[str, list[str]] = {v: [] for v in contract.HOSTS_KEY_BY_CHANNEL.values()}
        for r in rows:
            hp = _host_port(r)
            if hp not in targets:                                   # 同一 host:port 可能被多个账号各采到一行
                targets.append(hp)
            key = contract.HOSTS_KEY_BY_CHANNEL.get(r["channel"] or "")
            if key and hp not in hosts[key]:
                hosts[key].append(hp)
        self._db.put_setting(contract.SETTING_PROBE_TARGETS, targets, updated_by=actor)
        # ``adopted`` 回**行 id 数组**(与 ``observed_ids`` 同一维度,也与 Agent 侧 FakeWinAgent 的形状一致);
        # 完整行放 ``adopted_rows``,给 ``P-ENV`` 面板直接渲染,不用再拉一次 ``?kind=observed``。
        return {"adopted": [int(r["id"]) for r in rows], "adopted_rows": rows,
                "targets": targets, "hosts_by_channel": hosts}
