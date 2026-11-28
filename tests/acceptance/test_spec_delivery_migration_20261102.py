"""B1 独立迁移门：合同 §3.1；只用内存库与临时迁移输入。"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from qtrade_agent.store import Store
from qtrade_agent.store import store as module


@pytest.mark.parametrize("relative,digest", [
    ("schema_agent.sql", "c63d8228e1bc02bdb6059c5822cce1bc0a7748f360a3447a475377bf2412c996"),
    ("migrations/0002_native_identity_epoch.sql", "6a5beebb3424c5b632961fdeea8fa53d74da37fa4cf1ba95ba661e0d0ea0dc32"),
    ("migrations/0003_message_reply.sql", "101e3fbaff7aedae57b7d2b01a77de3d14b23b6d87c45f3ed1b4b681a78850b6"),
])
def test_published_schema_bytes_remain_unchanged(relative, digest):
    path = Path(module.SCHEMA_PATH).parent / relative
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, "禁止重写已发布基线/迁移消红"


def test_version_insert_failure_rolls_back_real_migration_ddl(tmp_path):
    """不依赖未来 0004：版本行失败，实际 _apply_script 不得留下表和索引。"""
    script = tmp_path / "9000_b1_atomic_probe.sql"
    script.write_text("CREATE TABLE b1_probe(id INTEGER PRIMARY KEY, value TEXT);\n"
                      "CREATE INDEX b1_probe_value ON b1_probe(value);\n")
    s = Store(":memory:").open()
    try:
        before = [tuple(r) for r in s.con.execute("SELECT * FROM schema_version")]
        s.con.execute("CREATE TRIGGER b1_reject_version BEFORE INSERT ON schema_version "
                      "WHEN NEW.version=9000 BEGIN SELECT RAISE(ABORT,'b1_version_failure'); END")
        with pytest.raises(sqlite3.IntegrityError, match="b1_version_failure"):
            s._apply_script(9000, script.stem, script.read_text())
        objects = s.con.execute("SELECT name FROM sqlite_master WHERE name IN "
                                "('b1_probe','b1_probe_value')").fetchall()
        assert not objects, "DDL 已提交但版本写入失败：必须连表/索引一起回滚"
        assert not s.con.in_transaction
        assert [tuple(r) for r in s.con.execute("SELECT * FROM schema_version")] == before
        s.con.execute("DROP TRIGGER b1_reject_version")
        s._apply_script(9000, script.stem, script.read_text())
        row = s.con.execute("SELECT * FROM schema_version WHERE version=9000").fetchone()
        assert row["checksum"] == hashlib.sha256(script.read_bytes()).hexdigest()
    finally:
        s.close()


def migration4():
    path = Path(module.MIGRATIONS_DIR) / "0004_mail_delivery_obligation.sql"
    assert path.is_file(), "B1 合同要求新增 0004_mail_delivery_obligation.sql；不能修改已发布脚本"
    return path


def test_0004_registered_with_its_own_checksum_and_strict_table():
    path = migration4()
    s = Store(":memory:").open()
    try:
        row = s.con.execute("SELECT * FROM schema_version WHERE version=4").fetchone()
        assert row is not None and row["name"] == path.stem
        assert row["checksum"] == hashlib.sha256(path.read_bytes()).hexdigest()
        tables = {r["name"]: r for r in s.con.execute("PRAGMA table_list")}
        assert tables["mail_delivery_obligation"]["strict"] == 1
        columns = {r["name"]: r for r in s.con.execute("PRAGMA table_info(mail_delivery_obligation)")}
        required = set("id notice_key version_kind version_key account_id native_uid identity_epoch channel "
                       "native_session_id native_key local_message_id ext_msg_id facts_json media_json route_id "
                       "route_revision route_snapshot_json template_id template_version template_snapshot_json "
                       "source_ts_ms first_seen_ms expires_ms evidence_expires_ms state next_attempt_ms attempts "
                       "reason row_revision updated_ms outbox_id".split())
        assert required <= columns.keys()
        nullable = set("id local_message_id route_id route_revision route_snapshot_json template_id "
                       "template_version template_snapshot_json reason outbox_id".split())
        assert all(columns[k]["notnull"] for k in required - nullable)
        assert not any(r["on_delete"] == "CASCADE" for r in s.con.execute(
            "PRAGMA foreign_key_list(mail_delivery_obligation)"))
        indexes = set()
        for index in s.con.execute("PRAGMA index_list(mail_delivery_obligation)"):
            columns = tuple(r["name"] for r in s.con.execute('PRAGMA index_info("' + index["name"] + '")'))
            indexes.add(columns)
        assert {("state", "next_attempt_ms", "id"), ("expires_ms", "id"),
                ("evidence_expires_ms", "id"), ("local_message_id",)} <= indexes
    finally:
        s.close()


def row_values(**overrides):
    row = dict(notice_key="notice-a", version_kind="initial", version_key="initial:1",
               account_id="qq01", native_uid="900001", identity_epoch=0, channel="qq",
               native_session_id="900002", native_key="900002:1", ext_msg_id="900002:1",
               facts_json="{}", media_json="[]", source_ts_ms=1000, first_seen_ms=1000,
               expires_ms=2000, evidence_expires_ms=3000, state="SUPPRESSED", reason="no_route",
               updated_ms=1000)
    row.update(overrides)
    return row


def insert(c, values):
    return c.execute("INSERT INTO mail_delivery_obligation (" + ",".join(values) + ") VALUES ("
                     + ",".join("?" for _ in values) + ")", tuple(values.values()))


@pytest.mark.parametrize("bad", [
    {"version_kind": "random"}, {"identity_epoch": -1}, {"channel": "email"},
    {"facts_json": "{"}, {"media_json": "{"}, {"route_snapshot_json": "{"},
    {"template_snapshot_json": "{"}, {"native_uid": None}, {"attempts": "invalid"},
])
def test_0004_rejects_invalid_business_facts(bad):
    migration4()
    s = Store(":memory:").open()
    try:
        s.ensure_account("qq01", "qq", self_uid="900001")
        with pytest.raises(sqlite3.IntegrityError):
            insert(s.con, row_values(**bad))
    finally:
        s.close()


@pytest.mark.parametrize("duplicate", [
    {"notice_key": "different-hash"},
    {"native_key": "different-source"},
])
def test_0004_both_business_uniqueness_constraints_are_enforced(duplicate):
    migration4()
    s = Store(":memory:").open()
    try:
        s.ensure_account("qq01", "qq", self_uid="900001")
        insert(s.con, row_values())
        with pytest.raises(sqlite3.IntegrityError):
            insert(s.con, row_values(**duplicate))
        insert(s.con, row_values(version_kind="revoke", version_key="revoke:1"))
        insert(s.con, row_values(notice_key="epoch-b", identity_epoch=1))
        assert s.con.execute("SELECT count(*) FROM mail_delivery_obligation").fetchone()[0] == 3
    finally:
        s.close()


def test_upgrade_preserves_old_rows_checksums_and_allows_future_migrations(tmp_path, monkeypatch):
    """可升级能力不永久钉 code_schema_version=4；仅临时目录添加未来探针。"""
    path = migration4()
    source = Path(module.MIGRATIONS_DIR)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for p in source.glob("*.sql"):
        if int(p.name[:4]) <= 3:
            (legacy / p.name).write_bytes(p.read_bytes())
    with monkeypatch.context() as m:
        m.setattr(module, "MIGRATIONS_DIR", str(legacy))
        s = Store(":memory:").open()
    try:
        s.ensure_account("qq01", "qq", self_uid="900001")
        s.cursor_set("qq01", "onebot_seq:900002", 42)
        s.settings_set("b1.legacy", {"kept": True}, actor="test")
        from qtrade_agent.models import Message, Session
        from qtrade_agent.mail.mail_store import MailStore
        message = Message(account_id="qq01", channel="qq", session=Session("qq01", "900002", "private"),
                          dir="in", type="text", text="legacy row", ts_ms=1000, source="onebot",
                          ext_msg_id="900002:42", reply={"status": "unparsed"})
        message._native_account_uid = "900001"
        s.ingest(message)
        MailStore(s).outbox_enqueue(kind="message", to_addrs="sink@b1.invalid", subject="legacy",
            body_text="legacy mail", rfc_message_id="<legacy@b1.invalid>", dedup_key="legacy", template_version="v1")
        protected = ("accounts", "cursors", "settings", "messages", "sessions", "mail_outbox")
        before = {t: [tuple(r) for r in s.con.execute("SELECT * FROM " + t)]
                  for t in ("schema_version", *protected)}
        s._migrate()
        for t in protected:
            assert [tuple(r) for r in s.con.execute("SELECT * FROM " + t)] == before[t]
        assert [tuple(r) for r in s.con.execute("SELECT * FROM schema_version WHERE version<=3")] == before["schema_version"]
        assert s.con.execute("SELECT count(*) FROM mail_delivery_obligation").fetchone()[0] == 0
        assert s.con.execute("SELECT count(*) FROM mail_outbox").fetchone()[0] == 1
        future = tmp_path / "future"
        future.mkdir()
        for p in source.glob("*.sql"):
            (future / p.name).write_bytes(p.read_bytes())
        n = module.code_schema_version() + 1
        probe = future / f"{n:04d}_b1_future_probe.sql"
        probe.write_text("CREATE TABLE b1_future(id INTEGER PRIMARY KEY);")
        with monkeypatch.context() as m:
            m.setattr(module, "MIGRATIONS_DIR", str(future))
            s._migrate()
            assert s.schema_version() == module.code_schema_version() == n
            s._migrate()
        assert s.con.execute("SELECT checksum FROM schema_version WHERE version=4").fetchone()[0] == hashlib.sha256(path.read_bytes()).hexdigest()
    finally:
        s.close()


def test_0004_one_outbox_can_belong_to_only_one_obligation():
    migration4()
    from qtrade_agent.mail.mail_store import MailStore
    s = Store(":memory:").open()
    try:
        s.ensure_account("qq01", "qq", self_uid="900001")
        oid = MailStore(s).outbox_enqueue(kind="message", to_addrs="sink@b1.invalid", subject="B1",
            body_text="B1", rfc_message_id="<b1-unique@b1.invalid>", dedup_key="b1-unique", template_version="v1")
        insert(s.con, row_values(outbox_id=oid))
        with pytest.raises(sqlite3.IntegrityError):
            insert(s.con, row_values(notice_key="other", native_key="900002:2", outbox_id=oid))
        s.con.execute("DELETE FROM mail_outbox WHERE id=?", (oid,))
        assert s.con.execute("SELECT count(*) FROM mail_delivery_obligation").fetchone()[0] == 1
    finally:
        s.close()
