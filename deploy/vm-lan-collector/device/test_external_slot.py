"""Development tests on a fresh local directory; never invoke Docker, ADB or a collector."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from qtrade_agent.config import AgentConfig
from qtrade_agent.runtime.runtime import Runtime

import external_slot as es


class SlotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        alias = self.root/"qd01"/"data"
        alias.parent.mkdir()
        alias.symlink_to(es.DATA)
        self.file = self.root/"synthetic.json"
        self.metadata = dict(es.EXPECTED, started="2026-01-01T00:00:00Z")
        self.file.write_text(json.dumps(self.metadata))
        cfg = AgentConfig.from_toml_dict({"runtime": {"redroid_image":"redroid/redroid@"+es.IMAGE_ID}})
        cfg, opts = es.external_device_options(cfg, accounts_dir=self.root, inspect_command=("/bin/cat", str(self.file)))
        self.options = opts
        self.runtime = Runtime(cfg=cfg, **opts, health=None, alerts=None, store=None)
        self.selector = {"channel":"qidian", "id":"qd01", "seq":1}

    async def test_original_inspection_maps_physical_id_and_volume(self):
        out = await self.runtime.inspect(self.selector, fresh=True)
        self.assertEqual((out.running, out.container_id), (True, es.CONTAINER_ID))
        self.assertEqual(os.readlink(out.data_dir), es.DATA)
        physical = await self.options["containers"].inspect(out.container)
        self.assertEqual(physical.name, es.CONTAINER)
        self.assertEqual(out.ports["adb_serial"], es.SERIAL)

    async def test_replaced_or_misconfigured_resources_fail_closed(self):
        for key, value in (("id","0"*64), ("image","other"), ("running",False), ("name","/other"),
                           ("slot","qd02"), ("station","other"), ("ports",[]), ("mount",["bind","/other",True])):
            with self.subTest(changed=key):
                self.file.write_text(json.dumps({**self.metadata, key:value}))
                with self.assertRaisesRegex(es.ExternalDeviceError, "IDENTITY_MISMATCH"):
                    await self.runtime.inspect(self.selector, fresh=True)
        self.file.write_text(json.dumps(self.metadata))
        alias=self.root/"qd01"/"data"
        alias.unlink();alias.symlink_to("/another-directory")
        with self.assertRaisesRegex(es.ExternalDeviceError, "ALIAS_MISMATCH"):
            await self.runtime.inspect(self.selector, fresh=True)

    async def test_new_container_and_external_side_effects_denied(self):
        c=self.options["containers"]; a=self.options["adb"]; f=self.options["fs"]
        for method,args in ((c.create,(None,)),(c.start,(es.LOGICAL,)),(c.stop,(es.LOGICAL,)),(c.remove,(es.LOGICAL,)),
                            (c.exec,(es.LOGICAL,"any")),(a.reconnect_all,([es.SERIAL],)),
                            (a.kill_server,()),(a.install,(es.SERIAL,"test.apk")),(f.ensure_dir,("/unused",)),
                            (f.purge_dir_contents,("/unused",)),(f.write_json,("/unused",{}))):
            with self.subTest(method=method):
                with self.assertRaises(es.ExternalDeviceError):
                    method(*args)
        with self.assertRaisesRegex(es.ExternalDeviceError,"SLOT_NOT_ASSIGNED"):
            await c.inspect("qtrade-qd02")
        with self.assertRaisesRegex(es.ExternalDeviceError,"SERIAL_MISMATCH"):
            await a.shell("other", "getprop sys.boot_completed")
        with self.assertRaisesRegex(es.ExternalDeviceError,"SERIAL_MISMATCH"):
            await a.root("other")
        with self.assertRaisesRegex(es.ExternalDeviceError,"OPERATION_NOT_ALLOWED"):
            await a.shell(es.SERIAL,"unapproved")
        with self.assertRaises(es.ExternalDeviceError):
            await self.runtime.provision(self.selector)

    async def test_missing_account_proof_never_creates_or_promotes_a_row(self):
        fake_assertion = lambda row: {"ready":True,"self_uid":"123456"}
        with self.assertRaisesRegex(es.ExternalDeviceError,"ATTACH_NATIVE_IDENTITY_UNVERIFIED"):
            await es.attach_existing_slot(SimpleNamespace(runtime=self.runtime), expected_uid="123456", identity_probe=fake_assertion)


if __name__ == "__main__":
    unittest.main()
