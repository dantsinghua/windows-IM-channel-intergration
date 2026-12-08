"""Frozen QTrade injection interfaces for one externally managed Android device."""
import asyncio
import json
import os
import subprocess
import struct
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from qtrade_agent.runtime.adb_backend import AdbShellResult
from qtrade_agent.runtime.backends import ContainerInfo

LOGICAL = "qtrade-qd01"
CONTAINER = "qtrade-vmlan-qd01"
CONTAINER_ID = os.environ.get(
    "QTRADE_VMLAN_CONTAINER_ID",
    "0b33e5ea01bed4c1d957105bd910abb850dc293d58ee4b7e456c2e2c48fa10d5",
)
IMAGE_ID = os.environ.get(
    "QTRADE_VMLAN_IMAGE_ID",
    "sha256:d1ca0815eb68139a43d25a835e374559e9d18f5d5cea1a4288d4657c0074fb8d",
)
DATA = "/var/lib/qtrade-vmlan-qd01/data"
SERIAL = "127.0.0.1:16001"
HELPER = ("/usr/bin/sudo", "-n", "/usr/local/libexec/qtrade-vmlan-qd01-inspect")
EXPECTED = {
    "id": CONTAINER_ID, "name": "/" + CONTAINER, "image": IMAGE_ID, "running": True,
    "station": CONTAINER, "slot": "qd01", "mount": ["bind", DATA, True],
    "ports": [{"HostIp": "127.0.0.1", "HostPort": "16001"}],
}


class ExternalDeviceError(RuntimeError):
    pass


def deny(*args, **kwargs):
    raise ExternalDeviceError("EXTERNAL_DEVICE_OPERATION_NOT_ALLOWED")


class ExistingContainer:
    def __init__(self, root, command):
        self.alias = Path(root) / "qd01" / "data"
        self.command = tuple(command)

    def snapshot(self):
        try:
            if os.readlink(self.alias) != DATA:
                raise ExternalDeviceError("EXTERNAL_DATA_ALIAS_MISMATCH")
            result = subprocess.run(self.command, stdin=subprocess.DEVNULL, capture_output=True,
                                    check=True, timeout=8)
            record = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ExternalDeviceError("EXTERNAL_DEVICE_INSPECT_UNAVAILABLE") from error
        if not isinstance(record, dict) or any(json.dumps(record.get(k), sort_keys=True) != json.dumps(v, sort_keys=True) for k, v in EXPECTED.items()):
            raise ExternalDeviceError("EXTERNAL_DEVICE_IDENTITY_MISMATCH")
        return record

    async def inspect(self, name):
        if name != LOGICAL:
            raise ExternalDeviceError("EXTERNAL_SLOT_NOT_ASSIGNED")
        data = await asyncio.to_thread(self.snapshot)
        start = datetime.fromisoformat(data["started"].replace("Z", "+00:00"))
        return ContainerInfo(id=CONTAINER_ID, name=CONTAINER, running=True,
                             started_ms=int(start.timestamp() * 1000))

    async def ping(self):
        try:
            return (await self.inspect(LOGICAL)).running
        except (ValueError, ExternalDeviceError):
            return False

    create = start = stop = remove = exec = logs = deny


class ProtectedSlotFiles:
    """External Android storage is never created, purged, enumerated or read here."""
    ensure_dir = purge_dir_contents = purge_prefixed = read_json = write_json = deny


async def _request(reader, writer, service):
    payload = service.encode("ascii")
    writer.write(f"{len(payload):04x}".encode("ascii") + payload)
    await writer.drain()
    if await reader.readexactly(4) != b"OKAY":
        raise ExternalDeviceError("EXTERNAL_ADB_TRANSPORT_UNAVAILABLE")


class ExistingAdb:
    """Query only the existing ADB server. No adb CLI autostart or unbounded shell."""
    properties = frozenset(("getprop sys.boot_completed", "getprop ro.build.version.sdk",
                            "getprop ro.product.cpu.abilist", "whoami", "id -u"))

    def __init__(self, containers):
        self.containers = containers

    async def __read(self, serial, command, timeout=5):
        if serial != SERIAL:
            raise ExternalDeviceError("EXTERNAL_ADB_SERIAL_MISMATCH")
        async with asyncio.timeout(min(timeout, 8)):
            reader, writer = await asyncio.open_connection("127.0.0.1", 16000, limit=4096)
            try:
                await _request(reader, writer, "host:transport:" + SERIAL)
                await _request(reader, writer, "shell,v2,raw:" + command)
                body = bytearray()
                while True:
                    kind, size = struct.unpack("<BI", await reader.readexactly(5))
                    if size > 4096 - len(body) or kind not in (1, 2, 3):
                        raise ExternalDeviceError("EXTERNAL_ADB_INVALID_RESPONSE")
                    data = await reader.readexactly(size)
                    if kind == 3:
                        if data != b"\x00":
                            raise ExternalDeviceError("EXTERNAL_ADB_METADATA_FAILED")
                        break
                    if kind == 2 and data:
                        raise ExternalDeviceError("EXTERNAL_ADB_METADATA_FAILED")
                    body.extend(data)
            finally:
                writer.close()
                await writer.wait_closed()
        return body.decode("utf-8").strip()

    async def session_processes(self, serial):
        from native_identity import PROC
        return await self.__read(serial, PROC)

    async def session_focus(self, serial):
        from native_identity import FOCUS
        return await self.__read(serial, FOCUS)

    async def session_login_xml(self, serial):
        from native_identity import LAST_LOGIN_PATH
        return await self.__read(serial, "cat " + LAST_LOGIN_PATH)

    async def session_db_ready(self, serial, uid):
        from native_identity import db_check_command
        return await self.__read(serial, db_check_command(uid))

    async def shell(self, serial, cmd):
        if cmd not in self.properties:
            deny()
        return await self.__read(serial, cmd)

    async def shell_result(self, serial, cmd, *, timeout_s):
        if cmd not in self.properties:
            deny()
        return AdbShellResult(0, await self.__read(serial, cmd, timeout_s))

    async def devices(self):
        await self.shell(SERIAL, "getprop sys.boot_completed")
        return {SERIAL: "device"}

    async def package_installed(self, serial, package):
        if package != "com.tencent.qidian":
            deny()
        raw = await self.__read(serial, "pm list packages --show-versioncode com.tencent.qidian")
        return raw == "package:com.tencent.qidian versionCode:6907"

    async def root(self, serial):
        if serial != SERIAL:
            raise ExternalDeviceError("EXTERNAL_ADB_SERIAL_MISMATCH")
        async with asyncio.timeout(8):
            reader, writer = await asyncio.open_connection("127.0.0.1", 16000, limit=4096)
            try:
                await _request(reader, writer, "host:transport:" + SERIAL)
                await _request(reader, writer, "root:")
                await reader.read(256)
            finally:
                writer.close()
                await writer.wait_closed()

    connect = disconnect = install = forward_remove = kill_server = reconnect_all = deny


def external_device_options(cfg, *, accounts_dir=None, inspect_command=HELPER):
    """Supply the three existing AgentApp injection parameters without starting an agent."""
    root = os.fspath(accounts_dir if accounts_dir is not None else cfg.runtime.accounts_dir)
    if not Path(root).is_absolute():
        raise ValueError("accounts_dir must be absolute")
    if cfg.runtime.redroid_image != "redroid/redroid@" + IMAGE_ID:
        raise ExternalDeviceError("EXTERNAL_IMAGE_PIN_MISMATCH")
    containers = ExistingContainer(root, inspect_command)
    cfg = replace(cfg, runtime=replace(cfg.runtime, accounts_dir=root))
    return cfg, {"containers": containers, "adb": ExistingAdb(containers), "fs": ProtectedSlotFiles()}


async def attach_existing_slot(agent, *, expected_uid, identity_probe=None):
    """Prove the fixed physical account, without navigation, mutation or DB registration."""
    import native_identity
    if not isinstance(expected_uid, str) or not expected_uid.isascii() or not expected_uid.isdigit():
        raise ExternalDeviceError("EXTERNAL_EXPECTED_ACCOUNT_INVALID")
    view = await agent.runtime.inspect({"id":"qd01", "seq":1, "channel":"qidian"}, fresh=True)
    if not (view.exists and view.running and view.container_id == CONTAINER_ID):
        raise ExternalDeviceError("EXTERNAL_DEVICE_IDENTITY_MISMATCH")
    if identity_probe is not None:
        raise ExternalDeviceError("ATTACH_NATIVE_IDENTITY_UNVERIFIED")
    adb = agent.runtime._adb  # The same frozen Runtime injection used by the account service.
    if not isinstance(adb, ExistingAdb):
        raise ExternalDeviceError("ATTACH_NATIVE_IDENTITY_UNVERIFIED")
    generation = await adb.containers.inspect(LOGICAL)
    try:
        proof = await native_identity.observe(adb, SERIAL, expected_uid)
        if proof is not None and not await adb.package_installed(SERIAL, "com.tencent.qidian"):
            proof = None
    except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError) as exc:
        raise ExternalDeviceError("ATTACH_NATIVE_IDENTITY_UNVERIFIED") from exc
    if not proof:
        raise ExternalDeviceError("ATTACH_NATIVE_IDENTITY_UNVERIFIED")
    if await adb.containers.inspect(LOGICAL) != generation:
        raise ExternalDeviceError("EXTERNAL_DEVICE_CHANGED_DURING_READ")
    return {**proof, "slot":"qd01", "uid":expected_uid, "container_id":CONTAINER_ID,
            "serial":SERIAL, "app_version":"6.9.7"}
