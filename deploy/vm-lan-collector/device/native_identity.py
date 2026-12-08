"""Silent root-backed Qidian session verification without UI navigation or logcat scraping."""
import math
import re
import shlex
import xml.etree.ElementTree as ET

WINDOW_SECONDS = 60

PROC = r"""p=$(pm list packages -U com.tencent.qidian | awk '$1=="package:com.tencent.qidian" && NF==2 {sub(/^uid:/,"",$2); print $2}')
case "$p" in ''|*[!0-9]*) exit 3;; esac
ps -A -o UID,PID,NAME | awk -v uid="$p" '$1==uid && ($3=="com.tencent.qidian" || $3=="com.tencent.qidian:MSF"){print ($3=="com.tencent.qidian"?"app":"msf"),$2}' |
while read -r role pid; do
 ticks=$(awk '{print $22}' "/proc/$pid/stat") || exit 3
 printf '%s %s %s %s\n' "$role" "$p" "$pid" "$ticks"
done
printf 'clock %s %s %s\n' "$(date +%s.%N)" "$(cut -d' ' -f1 /proc/uptime)" "$(getconf CLK_TCK)" """

FOCUS = r"""dumpsys activity activities | sed -nE 's@.*mResumedActivity: ActivityRecord[{][^ ]+ u[0-9]+ ([a-zA-Z0-9_.]+)/([a-zA-Z0-9_.]+) .*@\1/\2@p' | head -1"""

LAST_LOGIN_PATH = "/data/data/com.tencent.qidian/shared_prefs/Last_Login.xml"


def _processes(raw):
    procs = {}
    clock = None
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) != 4:
            raise ValueError("invalid session metadata")
        role, *rest = fields
        if role in ("app", "msf") and role not in procs and all(re.fullmatch(r"[1-9][0-9]*", n) for n in rest):
            procs[role] = tuple(map(int, rest))
        elif role == "clock" and clock is None:
            clock = tuple(map(float, rest))
        else:
            raise ValueError("invalid process identity")
    if (set(procs) != {"app", "msf"} or procs["app"][0] != procs["msf"][0]
            or procs["app"][1] == procs["msf"][1] or clock is None
            or not all(math.isfinite(x) and x > 0 for x in clock)):
        raise ValueError("unverified process identity")
    return procs, clock


def parse_login_uid(raw):
    if not isinstance(raw, str) or not raw or len(raw) > 16384 or "<!DOCTYPE" in raw or "<!ENTITY" in raw:
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    if root.tag != "map":
        return None
    values = [node.text for node in root if node.tag == "string" and node.get("name") == "uin"]
    if len(values) != 1:
        return None
    uid = values[0]
    return uid if isinstance(uid, str) and re.fullmatch(r"[1-9][0-9]{4,19}", uid) else None


def db_check_command(expected_uid):
    if not isinstance(expected_uid, str) or not re.fullmatch(r"[1-9][0-9]{4,19}", expected_uid):
        raise ValueError("invalid expected uid")
    db_path = f"/data/data/com.tencent.qidian/databases/{expected_uid}.db"
    return f"test -r {shlex.quote(db_path)} && test -s {shlex.quote(db_path)} && echo READY"


def signed_out(focus):
    if not isinstance(focus, str) or "/" not in focus:
        return True
    activity = focus.split("/", 1)[-1].lower()
    return (any(word in activity for word in ("logout", "switchaccount", "accountmanage", "login"))
            and not activity.endswith(".logininfoactivity"))


async def observe(adb, serial, expected_uid):
    if not isinstance(expected_uid, str) or not re.fullmatch(r"[1-9][0-9]{4,19}", expected_uid):
        return None
    pre, (now, uptime, hz) = _processes(await adb.session_processes(serial))
    focus = await adb.session_focus(serial)
    if signed_out(focus):
        return None
    uid = parse_login_uid(await adb.session_login_xml(serial))
    if uid != expected_uid:
        return None
    if await adb.session_db_ready(serial, expected_uid) != "READY":
        return None
    post, (checked, uptime2, hz2) = _processes(await adb.session_processes(serial))
    latest_focus = await adb.session_focus(serial)
    if signed_out(latest_focus):
        return None
    if pre != post or hz != hz2 or checked < now or abs((checked - now) - (uptime2 - uptime)) > 5.0:
        return None
    return {
        "uid": uid,
        "observed_at": checked,
        "expires_at": checked + WINDOW_SECONDS,
        "source": "native_root_prefs",
    }
