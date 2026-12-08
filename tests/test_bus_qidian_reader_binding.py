"""The confirmation poll must use the registered device of the command's account."""
from types import SimpleNamespace

from qtrade_agent.adapters.qidian.maindb import AdbMainDb, LocalSqliteMainDb
from qtrade_agent.app import AgentApp
from qtrade_agent.bus.bus import Bus
from qtrade_agent.store import Store


def test_bus_confirmation_uses_each_registered_qidian_reader(tmp_path):
    store = Store(str(tmp_path / "agent.db")).open()
    try:
        bus = SimpleNamespace(store=store)
        app = SimpleNamespace(store=store, _maindb_factory=None)
        for slot, uid, serial in (
            ("qd01", "10001", "127.0.0.1:16651"),
            ("qd02", "10002", "127.0.0.1:16678"),
        ):
            store.create_account(channel="qidian", label=slot, login_mode="manual", quota_mb=256)
            store.transition(slot, "running", self_uid=uid, desired_state="running")
            store.upsert_runtime(slot, kind="redroid", adb_serial=serial)
            account = Bus._load_account(bus, slot)
            reader = AgentApp._maindb_for_uid(app, uid, account)
            assert isinstance(reader, AdbMainDb)
            assert (reader.serial, reader.server_port) == (serial, 16000)

        store.upsert_runtime("qd02", kind="redroid", adb_serial=None)
        account = Bus._load_account(bus, "qd02")
        assert isinstance(AgentApp._maindb_for_uid(app, "10002", account), LocalSqliteMainDb)
        assert Bus._load_account(bus, "qd99") is None
    finally:
        store.close()
