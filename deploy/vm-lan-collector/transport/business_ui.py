"""Qidian UI operations from a signed account command on the station-owned device."""
import re
import shlex

from external_slot import LOGICAL, SERIAL
from qtrade_agent.adapters.qidian.ui_controls import UI_DUMP_CMD, UI_DUMP_PATH
from qtrade_agent.adapters.qidian.writers import check_writer
from qtrade_agent.bus import qidian_claim
from qtrade_agent.bus.native_guard import require_native_permission
from qtrade_agent.runtime.backends import AdbCliBackend

PACKAGE = 'com.tencent.qidian'
LAUNCH = 'am start -n com.tencent.qidian/com.tencent.mobileqq.activity.SplashActivity'
LAUNCH_CLEAR_TOP = 'am start --activity-clear-top --activity-single-top -n com.tencent.qidian/com.tencent.mobileqq.activity.SplashActivity'
IME = 'com.android.adbkeyboard/.AdbIME'
IME_COMMANDS = {'ime list -s', 'settings get secure default_input_method', f'ime enable {IME}', f'ime set {IME}'}
NO_FOCUS_GATE = {'dumpsys window', LAUNCH, *IME_COMMANDS}
INPUT = 'am broadcast -a ADB_INPUT_B64 --es msg '
FOCUS = "dumpsys window | sed -n '/^[[:space:]]*mCurrentFocus=/p'"
WINDOW = r"Window\{[0-9a-fA-F]{1,16} u0 com\.tencent\.qidian/[A-Za-z0-9_.$]{1,180}\}"
FINAL_TAP = (
    "qtrade_focus=$(dumpsys window | sed -n 's/^[[:space:]]*mCurrentFocus=//p'); "
    "if [ \"$qtrade_focus\" != '{window}' ]; then "
    "echo QTRADE_FOCUS_CHANGED; exit 42; fi; "
    "input tap {x} {y} && echo QTRADE_TAP_OK"
)
TAP_RE = re.compile(r'input tap (\d{1,4}) (\d{1,4})')
DUMP_ID = re.compile(r'/data/local/tmp/qtrade-ui-([0-9a-f]{32})\.xml')
ALLOWED = {'dumpsys window','dumpsys activity top',*IME_COMMANDS,
           'am broadcast -a ADB_CLEAR_TEXT','input keyevent 4',LAUNCH}

def allowed_command(command):
    if command in ALLOWED:
        return True
    tap = TAP_RE.fullmatch(command)
    if tap:
        return int(tap[1]) < 720 and int(tap[2]) < 1280
    if command.startswith(INPUT):
        value=command[len(INPUT):]
        return bool(re.fullmatch(r'[A-Za-z0-9+/]+={0,2}',value)) and len(value)%4==0
    dump=DUMP_ID.search(command)
    if dump:
        path=UI_DUMP_PATH.format(nonce=dump[1])
        return command==UI_DUMP_CMD.format(nonce=dump[1])+f'; qtrade_ui_status=$?; rm -f {path}; exit "$qtrade_ui_status"'
    if not command.startswith('timeout 2 sh -c '):
        return False
    try:
        argv=shlex.split(command)
    except ValueError:
        return False
    if len(argv)!=5 or argv[:4]!=['timeout','2','sh','-c']:
        return False
    window=re.search(WINDOW,argv[4]);tap=TAP_RE.search(argv[4])
    if not (window and tap and int(tap[1])<720 and int(tap[2])<1280):
        return False
    check=FINAL_TAP.format(window=window[0],x=tap[1],y=tap[2])
    return argv[4]==check and command=='timeout 2 sh -c '+shlex.quote(check)

def require_claim(serial):
    cmd=qidian_claim.current()
    if (serial!=SERIAL or cmd is None or cmd.account_id!='qd01'
            or not re.fullmatch(r'(?:qd01:)?[0-9]{5,20}',str(cmd.args.get('session','')))):
        raise RuntimeError('STATION_UI_REQUIRES_SIGNED_PRIVATE_COMMAND')
    require_native_permission()
    check_writer()

class BusinessUiAdb:
    def __init__(self, containers, *, backend=None):
        self.containers=containers
        self.backend=backend or AdbCliBackend('/usr/bin/adb',16000)
        self._verified_claim=None

    async def shell_result(self,serial,cmd,*,timeout_s):
        require_claim(serial)
        if not allowed_command(cmd):
            raise RuntimeError('STATION_UI_OPERATION_UNSUPPORTED')
        current_claim=qidian_claim.current()
        if self._verified_claim is not current_claim:
            view=await self.containers.inspect(LOGICAL)
            if not view or not view.running:
                raise RuntimeError('STATION_DEVICE_OFFLINE')
            self._verified_claim=current_claim
        if cmd not in NO_FOCUS_GATE:
            current=await self.backend.shell_result(serial,FOCUS,timeout_s=3)
            rows=[line.strip() for line in current.output.splitlines() if line.strip()]
            if (current.returncode or len(rows)!=1 or not re.fullmatch(r'mCurrentFocus='+WINDOW,rows[0])
                    or re.search(r'(?:^|[./])LoginActivity\b|Password|Captcha',rows[0],re.I)):
                raise RuntimeError('STATION_QIDIAN_FOREGROUND_UNAVAILABLE')
        require_claim(serial)
        effective=FOCUS if cmd=='dumpsys window' else (LAUNCH_CLEAR_TOP if cmd==LAUNCH else cmd)
        if cmd.startswith('uiautomator dump '):
            effective='umask 077; '+effective
        return await self.backend.shell_result(serial,effective,timeout_s=timeout_s)

    async def shell(self,serial,cmd):
        result=await self.shell_result(serial,cmd,timeout_s=30)
        if result.returncode:
            raise RuntimeError('STATION_UI_ACTION_FAILED')
        return result.output
