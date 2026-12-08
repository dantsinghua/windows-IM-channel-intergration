"""External persisted-container admission using the production pool and account service."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from qtrade_agent.config import AgentConfig
from qtrade_agent.pool_calibrate import Suggestion
from qtrade_agent.runtime import FakeAdb, FakeContainers
from qtrade_agent.runtime.backends import ContainerInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from station import StationApp
from station_capacity import SlotAdmissionPool

MIB = 1048576
UID = "10001"
CID = "a" * 64


def readings(available=2000, anon=1600):
    return dict(anon_bytes=anon*MIB, current_bytes=(anon+180)*MIB, max_bytes=3584*MIB,
                total_kib=5921*1024, available_kib=available*1024)


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.path = self.root / "calibration.json"
        self.end = time.time() - 3
        self.live = dict(cgroup_inode=77, **readings())
        self.manifest = dict(container_id=CID, cgroup_inode=77, ended_at=self.end, samples=[
            dict(elapsed=i, unix=self.end - 305 + i,
                 rss_kib={"docker": 80*1024, "containerd": 70*1024, "qtrade-vmlan-qd01-collector": 50*1024},
                 **readings()) for i in range(0, 306, 5)])
        self.write()
        device = FakeContainers()
        self.device = ContainerInfo(id=CID, name="qtrade-vmlan-qd01", running=True, started_ms=int((self.end-600)*1000))
        device.inspect = AsyncMock(return_value=self.device)
        async def probe(agent, *, expected_uid):
            now = time.time()
            return dict(uid=UID, slot="qd01", serial="127.0.0.1:16001", container_id=CID,
                        observed_at=now, expires_at=now+60, app_version="6.9.7")
        self.agent = StationApp(AgentConfig(), db_path=str(self.root/"agent.db"), data_dir=str(self.root),
                                containers=device, adb=FakeAdb(), expected_uid=UID, reporting_seed={"workbench_id": "station"},
                                capacity_file=self.path, wsl_total_mb=5921, device_probe=probe, business_ui_factory=None).open()
        self.addCleanup(self.agent.store.close)
        self.agent.calibrator.apply(Suggestion(wsl_reserved_mb=4423, evidence={"trigger":"zero_account_5min"}))
        mock = patch("station_capacity.live_memory", side_effect=lambda _: self.live.copy())
        mock.start()
        self.addCleanup(mock.stop)

    def write(self):
        self.path.write_text(json.dumps(self.manifest))
        self.path.chmod(0o600)

    def reserve(self):
        return self.agent.store.pool_get("wsl")["reserved_mb"]

    async def test_double_charge_corrected_after_slot_admitted(self):
        pool = self.agent.pool
        self.assertFalse(pool.can_add("qidian")[0])
        self.assertEqual(pool.free_mb(), 1498)
        candidate = SlotAdmissionPool(pool, 3033)
        self.assertTrue(candidate.can_add("qidian")[0])
        self.assertEqual(candidate.can_add("qq"), pool.can_add("qq"))
        await self.agent.attach_station_account()
        self.assertEqual(self.reserve(), 3033)
        self.assertEqual(pool.free_mb(), 328)
        self.assertEqual(pool.used_mb(), 2560)
        self.assertEqual(self.agent.store.get_account_full("qd01")["quota_mb"], 2560)
        self.assertEqual(self.agent.store.settings_get("seq.qidian"), 1)
        await self.agent.attach_station_account()
        self.assertEqual(self.reserve(), 3033)
        self.assertEqual(pool.free_mb(), 328)

    async def test_actual_pressure_and_projected_headroom_are_preserved(self):
        for mb, code in [(800, "STATION_MEMORY_PRESSURE"), (1300, "STATION_MEMORY_BUDGET_EXHAUSTED")]:
            with self.subTest(mb=mb):
                self.live.update(readings(available=mb))
                with self.assertRaisesRegex(RuntimeError, code):
                    await self.agent.attach_station_account()
                self.assertFalse(self.agent.store.list_accounts())
                self.assertEqual(self.reserve(), 4423)

    async def test_manual_limit_unmodified_and_no_credit_on_failure(self):
        self.agent.calibrator.apply(Suggestion(wsl_reserved_mb=4423), source="manual")
        with self.assertRaisesRegex(RuntimeError, "STATION_MEMORY_BUDGET_EXHAUSTED"):
            await self.agent.attach_station_account()
        self.assertEqual(self.reserve(), 4423)
        self.assertEqual(self.agent.store.pool_get("wsl")["source"], "manual")
        self.assertFalse(self.agent.store.list_accounts())

    async def test_total_refresh_can_preserve_a_verified_calibration(self):
        self.agent.pool.set_wsl_total(5921, source="default")
        await self.agent.attach_station_account()
        self.assertEqual(self.reserve(), 3033)

    async def test_unproven_default_or_changed_reserve_is_preserved(self):
        self.agent.store.pool_set("wsl", source="default", reserved_mb=4424)
        with self.assertRaisesRegex(RuntimeError, "STATION_MEMORY_BUDGET_EXHAUSTED"):
            await self.agent.attach_station_account()
        self.assertFalse(self.agent.store.list_accounts())
        self.assertEqual(self.reserve(), 4424)

    async def test_bad_generation_and_incomplete_evidence_block_without_allocating(self):
        self.live["cgroup_inode"] = 78
        with self.assertRaisesRegex(RuntimeError, "STATION_CAPACITY_EVIDENCE_INVALID"):
            await self.agent.attach_station_account()
        self.live["cgroup_inode"] = 77
        self.manifest["samples"] = self.manifest["samples"][2:]
        self.write()
        with self.assertRaisesRegex(RuntimeError, "STATION_CAPACITY_EVIDENCE_INVALID"):
            await self.agent.attach_station_account()
        self.assertFalse(self.agent.store.list_accounts())
        self.assertEqual(self.reserve(), 4423)

    async def test_external_running_container_prevents_zero_account_recalibration(self):
        self.agent.calibrator.zero_account_since_ms = 1
        await self.agent.calib_tick()
        self.assertIsNone(self.agent.calibrator.zero_account_since_ms)
        self.assertEqual(self.reserve(), 4423)

    async def test_retry_after_registered_row_and_before_calibration_commit(self):
        with patch.object(self.agent.calibrator, "apply", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                await self.agent.attach_station_account()
        self.assertEqual(self.reserve(), 4423)
        self.assertEqual(self.agent.pool.used_mb(), 2560)
        self.assertIsNone(self.agent.store.get_account_full("qd01")["self_uid"])
        await self.agent.attach_station_account()
        self.assertEqual(self.reserve(), 3033)
        self.assertEqual(self.agent.store.settings_get("seq.qidian"), 1)
        self.assertEqual(self.agent.store.get_account_full("qd01")["self_uid"], UID)

    async def test_actual_growth_and_cache_are_not_credited(self):
        self.live.update(readings(available=1650))
        with self.assertRaisesRegex(RuntimeError, "STATION_MEMORY_BUDGET_EXHAUSTED"):
            await self.agent.attach_station_account()
        self.assertFalse(self.agent.store.list_accounts())
        self.assertEqual(self.reserve(), 4423)
        for row in self.manifest["samples"]:
            row.update(readings(anon=500))
            row["current_bytes"] = 2200*MIB
        self.write()
        self.live.update(readings())
        with self.assertRaisesRegex(RuntimeError, "STATION_MEMORY_BUDGET_EXHAUSTED"):
            await self.agent.attach_station_account()
        self.assertFalse(self.agent.store.list_accounts())
        self.assertEqual(self.reserve(), 4423)


if __name__ == "__main__":
    unittest.main()
