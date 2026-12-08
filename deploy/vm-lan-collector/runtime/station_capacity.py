"""Attribute the running, externally owned container before reserving its slot."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import stat
import time

from qtrade_agent.monitor import LinuxProcReader, cgroup_candidates
from qtrade_agent.pool import Pool
from qtrade_agent.pool_calibrate import RESERVED_BUFFER_MB, RESERVED_MEAN_WINDOW_MIN, Suggestion


class CapacityEvidenceError(RuntimeError):
    pass


def require(condition):
    if not condition:
        raise CapacityEvidenceError("STATION_CAPACITY_EVIDENCE_INVALID")


def read_manifest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid in (os.geteuid(), 0)
                and not info.st_mode & 0o077 and info.st_size <= 1 << 20)
        data = stream.read((1 << 20) + 1)
        require(len(data) <= 1 << 20)
        return json.loads(data)


def live_memory(container_id):
    # Only exact full-ID cgroups are admissible, never name or host-level totals.
    candidates = cgroup_candidates("/sys/fs/cgroup", container_id, container_id)
    paths = {Path(p) for p in candidates if Path(p).is_dir()}
    require(len(paths) == 1)
    path, = paths
    inode = path.stat().st_ino
    limits = {key: int((path / file).read_text()) for key, file in
              (("current_bytes", "memory.current"), ("max_bytes", "memory.max"))}
    anon = [int(value) for name, value in (line.split() for line in (path / "memory.stat").read_text().splitlines())
            if name == "anon"]
    require(len(anon) == 1 and path.stat().st_ino == inode)
    mem = LinuxProcReader().meminfo()
    return {**limits, "anon_bytes": anon[0], "total_kib": int(mem["MemTotal"] * 1024),
            "available_kib": int(mem["MemAvailable"] * 1024), "cgroup_inode": inode}


def _memory_bytes(sample):
    totals = tuple(sample[k] for k in ("total_kib", "available_kib", "anon_bytes", "current_bytes", "max_bytes"))
    require(all(type(v) is int and v > 0 for v in totals))
    total, available, anon, current, limit = totals
    require(available <= total and anon <= current <= limit and anon <= (total - available) * 1024)
    return (total - available) * 1024 - anon


def measured_reserve(manifest, live, *, container_id, quota, old_reserved, now):
    require(manifest["container_id"] == container_id and manifest["cgroup_inode"] == live["cgroup_inode"])
    end, rows = manifest["ended_at"], manifest["samples"]
    require(type(end) in (float, int) and math.isfinite(end) and end <= now)
    require(isinstance(rows, list) and 2 <= len(rows) <= 4096)
    window = RESERVED_MEAN_WINDOW_MIN * 60
    duration = rows[-1]["elapsed"] - rows[0]["elapsed"]
    require(window <= duration and abs(rows[-1]["unix"] - end) <= 30)
    backgrounds, anonymous, overheads = [], [], []
    prev = None
    for row in rows:
        require(all(type(row[k]) in (int, float) and math.isfinite(row[k]) for k in ("elapsed", "unix")))
        if prev is not None:
            gap = row["elapsed"] - prev["elapsed"]
            require(0 < gap <= 30 and abs((row["unix"] - prev["unix"]) - gap) <= 2)
        prev = row
        require(row["total_kib"] == live["total_kib"] and row["max_bytes"] == live["max_bytes"])
        rss = row["rss_kib"]
        require(set(rss) == {"docker", "containerd", "qtrade-vmlan-qd01-collector"}
                and all(type(v) is int and v > 0 for v in rss.values()))
        overhead = sum(rss.values()) * 1024
        overheads.append(overhead)
        backgrounds.append(_memory_bytes(row) + overhead)
        anonymous.append(row["anon_bytes"])
    mib = 1048576
    baseline = math.ceil(sum(backgrounds) / (len(rows) * mib)) + RESERVED_BUFFER_MB
    current = math.ceil((_memory_bytes(live) + max(overheads)) / mib) + RESERVED_BUFFER_MB
    # Never credit more than this slot is actually charged or more than its
    # measured anonymous residency. All file cache and unrelated load stay charged.
    credit = min(quota, min(anonymous) // mib, live["anon_bytes"] // mib)
    reserved = max(baseline, current, old_reserved - credit)
    return Suggestion(wsl_reserved_mb=reserved, evidence={
        "trigger": "external_slot_measured", "container_id": container_id, "cgroup_inode": live["cgroup_inode"],
        "window_s": duration, "samples": len(rows), "ended_at": end, "mean_reserved_mb": baseline,
        "live_reserved_mb": current, "buffer_mb": RESERVED_BUFFER_MB, "max_credit_mb": credit})


def automatic_empty_baseline(wsl):
    calibration = json.loads(wsl.get("calibration_json") or "{}")
    evidence = calibration.get("evidence", {})
    # Pool._refresh_wsl_total sets source=default while preserving the previous
    # calibrated reserved value and report. Never credit an unproven default.
    return (wsl["source"] in ("calibrated", "default") and bool(wsl.get("calibrated_ms"))
            and evidence.get("trigger") == "zero_account_5min"
            and calibration.get("wsl", {}).get("reserved_mb") == wsl["reserved_mb"])


async def register_capacity(agent, proof, path):
    wsl = agent.store.pool_get("wsl")
    device = await agent._containers.inspect("qtrade-qd01")
    require(device and device.running and device.id == proof["container_id"])
    live = live_memory(proof["container_id"])
    _memory_bytes(live)
    require(live["total_kib"] // 1024 == wsl["total_mb"])
    available_mb = live["available_kib"] // 1024
    if agent.pressure.evaluate(available_mb) == "critical":
        raise RuntimeError("STATION_MEMORY_PRESSURE")
    quota = agent.pool.quota("qidian")
    growth_mb = max(0, quota - live["anon_bytes"] // 1048576)
    if available_mb - growth_mb < RESERVED_BUFFER_MB:
        raise RuntimeError("STATION_MEMORY_BUDGET_EXHAUSTED")
    # Preserve an administrator's budget and independent pool policy. Only the
    # documented automatic empty-account calibration can contain this overlap.
    if not automatic_empty_baseline(wsl) or agent.store.pool_get("windows")["source"] == "manual":
        return None
    require(device.started_ms is not None and
            device.started_ms + RESERVED_MEAN_WINDOW_MIN * 60000 <= wsl["calibrated_ms"] <= time.time() * 1000 + 1000)
    manifest = read_manifest(path)
    require(manifest["samples"] and device.started_ms is not None
            and manifest["samples"][0]["unix"] >= device.started_ms / 1000)
    require(await agent._containers.inspect("qtrade-qd01") == device)
    suggestion = measured_reserve(manifest, live, container_id=proof["container_id"],
                                  quota=quota, old_reserved=wsl["reserved_mb"], now=time.time())
    return suggestion


class SlotAdmissionPool:
    """Use Pool.can_add unchanged on the measured budget for exactly this create."""
    def __init__(self, original, reserved):
        self.original = original
        self.reserved = reserved

    def __getattr__(self, name):
        return getattr(self.original, name)

    def can_add(self, channel, **options):
        if channel == "qidian" and options in ({}, {"exclude_account_id": "qd01"}):
            return Pool.can_add(self, channel, **options)
        return self.original.can_add(channel, **options)

    def free_mb(self, *, exclude_account_id=None):
        total = self.original._store.pool_get("wsl")["total_mb"]
        return total - self.reserved - self.original.used_mb(exclude_account_id=exclude_account_id)
