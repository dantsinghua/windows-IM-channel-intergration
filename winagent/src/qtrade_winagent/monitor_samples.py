from __future__ import annotations
from typing import Any, Optional

from .db import filtered_rows


class HealthSamples:
    def write_sample(self, *, resolution: str, scope: str, subject: str, ts_ms: Optional[int] = None,
                     agg_max: Optional[dict[str, Any]] = None, **metrics: Any) -> None:
        """写一行 ``health_samples``(02 §3.2 列集;``extra_json`` 收纳不在固定列里的量)。"""
        import json
        cols = ("cpu_pct", "mem_mb", "mem_anon_mb", "mem_max_mb", "disk_free_mb", "disk_total_mb",
                "net_rx_kbps", "net_tx_kbps")
        vals = [metrics.pop(c, None) for c in cols]
        with self._db.tx() as con:
            con.execute(
                "INSERT INTO health_samples(ts_ms, resolution, scope, subject, cpu_pct, mem_mb, mem_anon_mb, mem_max_mb, "
                "disk_free_mb, disk_total_mb, net_rx_kbps, net_tx_kbps, extra_json, agg_max_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts_ms if ts_ms is not None else self._clock(), resolution, scope, subject,
                 *vals, json.dumps(metrics, ensure_ascii=False),
                 json.dumps(agg_max, ensure_ascii=False) if agg_max is not None else None))

    def _roll(self, src: str, dst: str, span_ms: int, now: int) -> int:
        """把 ``src`` 里**已经过完的整窗**聚合成一行 ``dst``;已存在同窗同 (scope,subject) 的行不重复做。"""
        import json
        boundary = (now // span_ms) * span_ms
        rows = self._db.query(
            "SELECT scope, subject, (ts_ms / ?) AS bucket, "
            "AVG(cpu_pct) a_cpu, MAX(cpu_pct) m_cpu, AVG(mem_mb) a_mem, MAX(mem_mb) m_mem, "
            "AVG(disk_free_mb) a_df, MIN(disk_free_mb) m_df, AVG(disk_total_mb) a_dt, "
            "AVG(net_rx_kbps) a_rx, MAX(net_rx_kbps) m_rx, AVG(net_tx_kbps) a_tx, MAX(net_tx_kbps) m_tx "
            "FROM health_samples WHERE resolution=? AND ts_ms < ? GROUP BY scope, subject, bucket",
            (span_ms, src, boundary))
        n = 0
        for r in rows:
            ts = int(r["bucket"]) * span_ms
            if self._db.one("SELECT id FROM health_samples WHERE resolution=? AND scope=? AND subject=? AND ts_ms=?",
                            (dst, r["scope"], r["subject"], ts)):
                continue
            with self._db.tx() as con:
                con.execute(
                    "INSERT INTO health_samples(ts_ms, resolution, scope, subject, cpu_pct, mem_mb, disk_free_mb, "
                    "disk_total_mb, net_rx_kbps, net_tx_kbps, extra_json, agg_max_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, dst, r["scope"], r["subject"], r["a_cpu"], r["a_mem"], r["a_df"], r["a_dt"], r["a_rx"], r["a_tx"],
                     "{}", json.dumps({"cpu_pct": r["m_cpu"], "mem_mb": r["m_mem"], "disk_free_mb_min": r["m_df"],
                                       "net_rx_kbps": r["m_rx"], "net_tx_kbps": r["m_tx"]}, ensure_ascii=False)))
            n += 1
        return n

    def metrics(self, *, scope: Optional[str] = None, subject: Optional[str] = None, since: Optional[int] = None,
                until: Optional[int] = None, resolution: str = "raw", limit: int = 2000) -> list[dict[str, Any]]:
        import json
        filters = ((bool(scope), "scope=?", scope),
                   (bool(subject), "subject=?", subject), (since is not None, "ts_ms >= ?", since),
                   (until is not None, "ts_ms <= ?", until))
        rows = filtered_rows(self._db, "SELECT * FROM health_samples WHERE resolution=?", filters, "ts_ms ASC",
                             limit=max(1, min(int(limit), 20000)), initial=(resolution,))
        for row in rows:
            row["extra"] = json.loads(row.pop("extra_json") or "{}")
            row["agg_max"] = json.loads(row.pop("agg_max_json") or "null")
        return list(rows)
