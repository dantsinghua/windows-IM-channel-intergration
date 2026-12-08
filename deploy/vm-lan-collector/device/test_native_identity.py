import unittest
from types import SimpleNamespace

from native_identity import _processes, observe, parse_login_uid, signed_out


VALID_XML = """<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<map>
    <string name="uin">3007378246</string>
</map>
"""


class FakeSilentAdb:
    def __init__(self, *, uid_xml=VALID_XML, focus="com.tencent.qidian/.activity.SplashActivity", db="READY"):
        self.uid_xml = uid_xml
        self.focus = focus
        self.db = db
        self.ticks = 1110.25

    async def session_processes(self, serial):
        self.ticks += 0.05
        return f"app 10020 12 88\nmsf 10020 13 91\nclock {self.ticks:.2f} {self.ticks - 1000:.2f} 100"

    async def session_focus(self, serial):
        return self.focus

    async def session_login_xml(self, serial):
        return self.uid_xml

    async def session_db_ready(self, serial, uid):
        return self.db


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_login_uid_accepts_only_single_numeric_uin(self):
        self.assertEqual(parse_login_uid(VALID_XML), "3007378246")
        for invalid in ("", "<other/>", "<map/>", VALID_XML.replace("3007378246", "abc"),
                        "<!DOCTYPE foo><map><string name='uin'>3007378246</string></map>"):
            self.assertIsNone(parse_login_uid(invalid))

    def test_signed_out_detects_login_and_logout_activities(self):
        self.assertFalse(signed_out("com.tencent.qidian/com.tencent.mobileqq.activity.SplashActivity"))
        self.assertFalse(signed_out("com.tencent.qidian/com.tencent.mobileqq.activity.ChatActivity"))
        self.assertTrue(signed_out("com.tencent.qidian/com.tencent.mobileqq.activity.LoginActivity"))
        self.assertTrue(signed_out(""))

    def test_processes_must_be_distinct_and_owned_by_same_installed_package_uid(self):
        ok = "app 10020 12 88\nmsf 10020 13 91\nclock 1110.25 105.30 100"
        roles, _ = _processes(ok)
        self.assertEqual(roles["msf"], (10020, 13, 91))
        for source in (ok.replace("msf 10020", "msf 10021"), ok.replace(" 13 ", " 12 "),
                       ok.replace("msf ", "wrong "), ok.replace("clock 1110.25", "clock nan")):
            with self.assertRaises(ValueError):
                _processes(source)

    async def test_observe_verifies_silent_root_prefs_and_db_without_ui_navigation(self):
        adb = FakeSilentAdb()
        proof = await observe(adb, "127.0.0.1:16001", "3007378246")
        self.assertIsNotNone(proof)
        self.assertEqual(proof["uid"], "3007378246")
        self.assertEqual(proof["expires_at"] - proof["observed_at"], 60)

        self.assertIsNone(await observe(adb, "127.0.0.1:16001", "9999999999"))
        self.assertIsNone(await observe(FakeSilentAdb(db="MISSING"), "127.0.0.1:16001", "3007378246"))
        self.assertIsNone(await observe(
            FakeSilentAdb(focus="com.tencent.qidian/.LoginActivity"), "127.0.0.1:16001", "3007378246"
        ))


if __name__ == "__main__":
    unittest.main()
