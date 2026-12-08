import asyncio
import shlex
from contextlib import contextmanager
from types import SimpleNamespace as NS
import unittest

from business_ui import BusinessUiAdb, FOCUS, INPUT, LAUNCH, SERIAL, allowed_command
from qtrade_agent.adapters.qidian.ui_controls import QidianControls
from qtrade_agent.adapters.qidian.ui_private import QidianPrivateChat
from qtrade_agent.bus import qidian_claim
from qtrade_agent.bus.native_guard import native_send_guard
from qtrade_agent.runtime.adb_backend import AdbShellResult

WINDOW = 'Window{abcd u0 com.tencent.qidian/com.tencent.mobileqq.activity.ChatActivity}'

class Device:
    def __init__(self):
        self.window = WINDOW
        self.calls = []
        self.running = True

    async def inspect(self, name):
        return NS(running=self.running)

    async def shell_result(self, serial, command, *, timeout_s):
        self.calls.append((serial, command))
        if command == FOCUS:
            return AdbShellResult(0, '  mCurrentFocus=' + self.window + '\n')
        return AdbShellResult(0, 'QTRADE_TAP_OK')

@contextmanager
def grant(account='qd01', permit=lambda: True):
    command = NS(account_id=account, args={'session':'qd01:123456'}, origin=NS(actor='fixture'))
    qidian_claim.issue(command,'fixture')
    with qidian_claim.executing(command), native_send_guard(permit):
        yield

class BusinessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device = Device()
        self.ui = BusinessUiAdb(self.device, backend=self.device)

    async def test_frozen_private_send_uses_original_window_check_once(self):
        with grant():
            sent=await QidianPrivateChat._tap_private_send(NS(_adb=self.ui),NS(id='qd01'),WINDOW,NS(center=(123,456)))
        self.assertTrue(sent)
        commands=[c for _,c in self.device.calls if c!=FOCUS]
        self.assertEqual(len(commands),1)
        self.assertIn('input tap 123 456',shlex.split(commands[0])[-1])

    async def test_frozen_xml_uses_fresh_private_dump(self):
        async def run(acct,cmd):
            return await self.ui.shell(SERIAL,cmd)
        with grant():
            await QidianControls._dump_xml(NS(_shell=run),NS(id='qd01'))
        self.assertTrue(self.device.calls[-1][1].startswith('umask 077; uiautomator dump '))
        self.assertIn('rm -f /data/local/tmp/qtrade-ui-',self.device.calls[-1][1])

    async def test_unissued_cancelled_wrong_slot_and_foreground(self):
        with self.assertRaises(RuntimeError):
            await self.ui.shell(SERIAL,'input tap 1 1')
        for account,permit in [('qd02',lambda:True),('qd01',lambda:False)]:
            with grant(account,permit),self.assertRaises(RuntimeError):
                await self.ui.shell(SERIAL,'input tap 1 1')
        self.assertEqual(self.device.calls,[])
        for self.device.window in ['Window{ab u0 other.app/.Main}', 'Window{ab u0 com.tencent.qidian/com.tencent.mobileqq.activity.LoginActivity}']:
            with grant(),self.assertRaises(RuntimeError):
                await self.ui.shell(SERIAL,INPUT+'YWJj')
        self.assertTrue(all(c==FOCUS for _,c in self.device.calls))

    async def test_ime_check_and_launch_allowed_before_qidian_foreground_and_login_info_not_blocked(self):
        self.device.window = 'Window{ab u0 other.app/.Main}'
        with grant():
            await self.ui.shell(SERIAL, 'ime list -s')
            await self.ui.shell(SERIAL, LAUNCH)
        self.assertIn('--activity-clear-top', self.device.calls[-1][1])
        self.device.window = 'Window{ab u0 com.tencent.qidian/com.tencent.mobileqq.activity.LoginInfoActivity}'
        with grant():
            await self.ui.shell(SERIAL, 'input keyevent 4')

    async def test_offline_or_other_serial_never_runs(self):
        with grant(),self.assertRaises(RuntimeError):
            await self.ui.shell('127.0.0.1:16002',LAUNCH)
        self.device.running=False
        with grant(),self.assertRaises(RuntimeError):
            await self.ui.shell(SERIAL,LAUNCH)
        self.assertEqual(self.device.calls,[])

    def test_frozen_ordinary_ops_and_reject_other_commands(self):
        for op in [LAUNCH,'dumpsys window','dumpsys activity top','ime list -s',
                   'ime enable com.android.adbkeyboard/.AdbIME','ime set com.android.adbkeyboard/.AdbIME',
                   'settings get secure default_input_method','am broadcast -a ADB_CLEAR_TEXT',
                   INPUT+'5L2g5aW9','input keyevent 4','input tap 719 1279']:
            self.assertTrue(allowed_command(op),op)
        for op in ['input tap 720 0','input tap 0 1280','input tap -1 0','input tap 1 1; other',
                   'am force-stop com.tencent.qidian',INPUT+'not base64','unknown','timeout 2 sh -c true']:
            self.assertFalse(allowed_command(op),op)
if __name__=='__main__':unittest.main()
