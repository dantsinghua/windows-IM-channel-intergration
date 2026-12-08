import tempfile
import unittest
from pathlib import Path

from gate import DeviceGate


class DeviceGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        root.chmod(0o700)
        for name in ("foreground.lock", "device.lock", "screen-ready.lock"):
            (root / name).touch(mode=0o600)
        self.gate = DeviceGate(root)

    async def test_foreground_blocks_exclusive_lock_and_allows_clean_release(self):
        async with self.gate.foreground():
            with self.gate.idle() as res:
                self.assertFalse(res.acquired)
        with self.gate.try_foreground() as acquired:
            self.assertTrue(acquired)

    def test_screen_registration_tracks_active_listener(self):
        self.assertFalse(self.gate.screen_registered())
        with self.gate.screen_server():
            self.assertTrue(self.gate.screen_registered())
        self.assertFalse(self.gate.screen_registered())


if __name__ == "__main__":
    unittest.main()
