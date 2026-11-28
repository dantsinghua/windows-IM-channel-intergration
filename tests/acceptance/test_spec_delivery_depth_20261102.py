"""B1 候选深度独验：合同 §3；真实 App/Store/Media/Mail，外部全部离线。

原72门保持原断言。本文件只复用独立测试夹具，不导入产品实现方测试。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest

from test_spec_delivery_obligations_20261102 import PNG, forbid_real_connect, rig_factory
from qtrade_agent.adapters.base import Account
from qtrade_agent.mail.backends import FakeSmtp
from qtrade_agent.models import Message, Session
from qtrade_agent.store import Store
from qtrade_agent.store import store as store_module


def mime(wire):
    return BytesParser(policy=policy.default).parsebytes(wire)


def attachments(wire):
    return [p.get_payload(decode=True) for p in mime(wire).iter_attachments()]


def originals(r):
    return r.rows("mail_delivery_obligation", "version_kind='original'")


def materialize(r):
    return r.app.mail.materialize_once(now_ms=r.clock())


async def native_images(r, refs):
    """真实 QQ session 和事件入口接收多附件，媒体下载逐件由真实 MediaStore 接管。"""
    await r.app.adapters["qq"].start(Account(id="qq01", channel="qq", state="running", self_uid="900001"))
    r.qq_started = True
    await r.app.adapters["qq"]._on_event_by_id("qq01", dict(post_type="message", self_id=900001,
        message_type="private", user_id=900002, message_id=51, message_seq=51, time=r.clock() // 1000,
        sender={"user_id": 900002, "nickname": "B1 multi"}, message=[
            {"type": "image", "data": {"file": f"b1-{i}.png", "url": ref}} for i, ref in enumerate(refs)]))
    return r.rows("messages")[0]


async def ready_one(r, index, blob=PNG):
    r.app.media.scan_messages()
    items = json.loads(r.rows("messages")[0]["media_json"])
    mid = items[index]["media_id"]
    row = r.app.media.get(mid)
    from qtrade_agent.media import ref_key
    r.downloader.blobs[ref_key(json.loads(row["origin_json"]))] = blob
    await r.app.media.fetch_into(mid, now_ms=r.clock())
    return r.app.media.get(json.loads(r.rows("messages")[0]["media_json"])[index]["media_id"])


@pytest.mark.parametrize("same_bytes", [False, True])
async def test_depth_multi_attachment_sets_keep_native_order_and_stable_versions(rig_factory, same_bytes):
    r = rig_factory()
    await native_images(r, ["https://b1.invalid/a", "https://b1.invalid/b"])
    await r.send()
    assert len(r.smtp.sent) == 1
    second_blob = PNG if same_bytes else PNG + b"B1 second distinct image"
    await ready_one(r, 1, second_blob)  # 原生第2件先就绪，不能把到达顺序当稳定序号。
    await r.send()
    first = originals(r)[0]
    assert attachments(r.smtp.sent[-1][2]) == [second_blob]
    await ready_one(r, 0)
    await r.send()
    obs = originals(r)
    assert len(obs) == 2 and len({o["version_key"] for o in obs}) == 2
    assert len(r.smtp.sent) == 3
    assert attachments(r.smtp.sent[-1][2]) == [PNG, second_blob]
    assert first["version_key"] in {o["version_key"] for o in obs}
    frozen = [(o["version_key"], o["outbox_id"], o["expires_ms"]) for o in obs]
    for item in json.loads(r.rows("messages")[0]["media_json"]):
        media = r.app.media.get(item["media_id"])
        r.app.media.put_bytes(r.app.media.read_file(media["id"]), kind="image",
            origin={k: item[k] for k in ("file", "url")}, message_id=r.rows("messages")[0]["id"])
    await r.send()
    assert len(r.smtp.sent) == 3
    assert [(o["version_key"], o["outbox_id"], o["expires_ms"]) for o in originals(r)] == frozen


@pytest.mark.parametrize("phase", ["before_materialize", "after_materialize"])
async def test_depth_missing_original_recovers_same_obligation_and_rfc(rig_factory, phase):
    r = rig_factory()
    await r.receive(image=True)
    await r.send()
    await r.ready()
    if phase == "after_materialize":
        assert materialize(r) == 1
    before = originals(r)[0]
    media = r.rows("media")[0]
    path = Path(r.app.media.abs_path(media["rel_path"]))
    parked = path.with_suffix(".b1-temporarily-missing")
    path.rename(parked)
    await r.send()
    waiting = originals(r)[0]
    assert len(r.smtp.sent) == 1 and waiting["attempts"] >= 1
    if phase == "after_materialize":
        mail = r.app.mail.ms.outbox_get(before["outbox_id"])
        assert mail["status"] == "RETRY"
        retry_at = mail["next_attempt_ms"]
    else:
        assert waiting["state"] == "WAIT_MEDIA"
        retry_at = waiting["next_attempt_ms"]
    parked.rename(path)
    r.clock.set_ms(retry_at)
    await r.send()
    after = originals(r)[0]
    assert len(originals(r)) == 1 and len(r.smtp.sent) == 2
    for key in ("id", "notice_key", "version_key", "expires_ms"):
        assert after[key] == before[key]
    if before["outbox_id"] is not None:
        assert after["outbox_id"] == before["outbox_id"]
        assert r.app.mail.ms.outbox_get(after["outbox_id"])["rfc_message_id"] == mail["rfc_message_id"]
    assert attachments(r.smtp.sent[-1][2]) == [PNG]


async def test_depth_missing_materialized_original_exhausts_without_sending(rig_factory):
    r = rig_factory()
    r.app.cfg.mail.outbound.max_attempts = 2
    await r.receive(image=True)
    await r.send()
    await r.ready()
    materialize(r)
    before = originals(r)[0]
    media = r.rows("media")[0]
    path = Path(r.app.media.abs_path(media["rel_path"]))
    path.rename(path.with_suffix(".b1-unavailable"))
    await r.send()
    mail = r.app.mail.ms.outbox_get(before["outbox_id"])
    r.clock.set_ms(mail["next_attempt_ms"])
    await r.send()
    failed = originals(r)[0]
    assert failed["state"] == "FAILED" and failed["reason"]
    assert r.app.mail.ms.outbox_get(before["outbox_id"])["status"] in {"DEAD", "DISCARDED"}
    attempts = failed["attempts"]
    r.clock.advance(86400_000)
    await r.send()
    assert originals(r)[0]["attempts"] == attempts and len(r.smtp.sent) == 1


def install_template(r):
    cur = r.store.con.execute("INSERT INTO mail_templates(name,kind,subject_pattern,compat_profile,created_ms,updated_ms) "
        "VALUES ('B1 deep','outbound','B1 {summary}','ibquote-163-v1',?,?)", (r.clock(), r.clock()))
    tid = cur.lastrowid
    r.store.con.execute("UPDATE mail_routes SET outbound_template_id=?", (tid,))
    r.app.mail.reload()
    return tid


@pytest.mark.parametrize("phase", ["before_materialize", "after_materialize"])
@pytest.mark.parametrize("change", ["template", "recipients", "session_override"])
async def test_depth_configuration_change_blocks_existing_version(rig_factory, phase, change):
    r = rig_factory()
    tid = install_template(r)
    await r.receive()
    if phase == "after_materialize":
        materialize(r)
    before = r.obligations()[0]
    if change == "template":
        r.store.con.execute("UPDATE mail_templates SET subject_pattern='Changed {summary}',version=version+1 WHERE id=?", (tid,))
    elif change == "recipients":
        r.store.con.execute("UPDATE mail_routes SET outbound_json=json_set(outbound_json,'$.to',json(?))",
                            ('["changed@b1.invalid"]',))
    else:
        r.store.con.execute("UPDATE mail_routes SET outbound_json=json_set(outbound_json,'$.session_overrides',json(?))",
            (json.dumps([{"session_id": "wx01:peer-b1", "to": ["session-changed@b1.invalid"], "cc": []}]),))
    r.app.mail.reload()
    await r.send()
    after = r.obligations()[0]
    assert after["state"] == "BLOCKED" and after["reason"] and not r.smtp.sent
    for key in ("notice_key", "version_key", "route_snapshot_json", "template_snapshot_json", "template_version"):
        assert after[key] == before[key]
    if before["outbox_id"]:
        assert r.app.mail.ms.outbox_get(before["outbox_id"])["status"] == "DISCARDED"


async def test_depth_invalid_template_blocks_and_retains_diagnostic(rig_factory):
    r = rig_factory()
    tid = install_template(r)
    r.store.con.execute("UPDATE mail_templates SET subject_pattern='{unknown_placeholder}' WHERE id=?", (tid,))
    await r.receive()
    await r.send()
    assert not r.smtp.sent
    assert r.obligations()[0]["state"] == "BLOCKED" and r.obligations()[0]["reason"]


async def test_depth_two_store_connections_claim_same_outbox_once(rig_factory, tmp_path):
    db = tmp_path / "two-owners.db"
    a, b = rig_factory(db_path=db), rig_factory(db_path=db)
    await a.receive()
    assert materialize(a) == 1
    barrier = threading.Barrier(2)

    def arrive():
        barrier.wait(timeout=5)

    a.smtp.connect_login = b.smtp.connect_login = arrive
    await asyncio.wait_for(asyncio.gather(a.send(), b.send()), timeout=10)
    assert len(a.smtp.sent) + len(b.smtp.sent) == 1
    assert len(a.obligations()) == len(a.rows("mail_outbox")) == 1
    assert a.rows("mail_outbox")[0]["status"] == "SENT"


@pytest.mark.parametrize("change", ["expires", "route", "revoke"])
async def test_depth_claim_rechecks_db_after_external_preparation(rig_factory, tmp_path, change):
    db = tmp_path / "claim-recheck.db"
    r = rig_factory(db_path=db)
    await r.receive("qq")
    materialize(r)
    before = r.obligations()[0]
    connection = sqlite3.connect(db, isolation_level=None)
    triggered = []

    def mutate_before_claim():
        assert not r.store.con.in_transaction
        triggered.append(True)
        if change == "expires":
            r.clock.set_ms(before["expires_ms"])
        elif change == "route":
            connection.execute("UPDATE mail_routes SET enabled=0 WHERE id=?", (before["route_id"],))
        else:
            # 独立线程中的假 SMTP 边界，用真实撤回事件完成同库事务。
            asyncio.run(r.app.adapters["qq"]._on_event_by_id("qq01", dict(post_type="notice", notice_type="friend_recall",
                self_id=900001, user_id=900002, message_id=1, operator_id=900002, time=r.clock() // 1000)))

    # sqlite3 的第二连接在调用线程中操作；连接是隔离临时文件，无宿主数据库。
    connection.close()

    def boundary():
        nonlocal connection
        connection = sqlite3.connect(db, isolation_level=None)
        try:
            mutate_before_claim()
        finally:
            connection.close()

    r.smtp.connect_login = boundary
    await r.send()
    assert triggered and not r.smtp.sent
    assert r.app.mail.ms.outbox_get(before["outbox_id"])["status"] == "DISCARDED"


async def test_depth_legacy_v3_ready_does_not_replay_historical_mail(rig_factory, tmp_path, monkeypatch):
    old_dir = tmp_path / "v3_migrations"
    old_dir.mkdir()
    for path in Path(store_module.MIGRATIONS_DIR).glob("*.sql"):
        if int(path.name[:4]) <= 3:
            (old_dir / path.name).write_bytes(path.read_bytes())
    db = tmp_path / "legacy-v3.db"
    with monkeypatch.context() as m:
        m.setattr(store_module, "MIGRATIONS_DIR", str(old_dir))
        legacy = Store(str(db)).open()
    try:
        assert legacy.schema_version() == 3
        legacy.ensure_account("wx01", "wechat", state="running", self_uid="wxid_b1")
        legacy.ingest(Message(account_id="wx01", channel="wechat", session=Session("wx01", "peer-b1", "private"),
            dir="in", type="image", text="legacy must not replay", ts_ms=1_793_577_500_000, source="chatlog",
            ext_msg_id="peer-b1:old", media=[{"kind": "image", "url": "https://b1.invalid/legacy"}]))
    finally:
        legacy.close()
    r = rig_factory(db_path=db)
    assert not r.obligations() and not r.rows("mail_outbox")
    await r.ready()
    assert r.rows("media")[0]["status"] == "ready"
    await r.send()
    assert not r.obligations(), "升级前历史消息的媒体 ready 不得回放新邮件义务"
    assert not r.rows("mail_outbox") and not r.smtp.sent


@pytest.mark.parametrize("phase", ["before_materialize", "after_materialize"])
async def test_depth_shorter_effective_retention_prevents_late_claim(rig_factory, phase):
    """合同§3.2：有效内容期只可缩短；重验期限不能继续沿用较长旧配置。"""
    r = rig_factory()
    r.store.patch_account("wx01", retention_days=2)
    await r.receive(text="B1 shorten retention")
    before = r.obligations()[0]
    assert before["expires_ms"] == before["source_ts_ms"] + 2 * 86400_000
    if phase == "after_materialize":
        materialize(r)
    r.store.patch_account("wx01", retention_days=1)
    r.clock.set_ms(before["source_ts_ms"] + 86400_000 + 1)
    await r.send()
    assert not r.smtp.sent, "有效保留期已缩短且已到期，不能继续按旧2天期限 claim"
    after = r.obligations()[0]
    assert after["expires_ms"] <= before["source_ts_ms"] + 86400_000
    assert after["state"] == "EXPIRED" and json.loads(after["facts_json"]) == {}


async def test_depth_disabled_mail_still_expires_private_obligation_content(rig_factory):
    """邮件停发不停止全局保留期清理；独立证据期内只留去重证据。"""
    r = rig_factory()
    r.store.patch_account("wx01", retention_days=2)
    await r.receive(text="B1 PRIVATE EXPIRED CONTENT")
    materialize(r)
    before = r.obligations()[0]
    r.app.cfg.mail.enabled = False
    r.clock.set_ms(before["expires_ms"] + 1)
    await r.app.cleanup_job_body()
    await r.send()
    assert not r.smtp.sent
    after = r.obligations()[0]
    assert after["state"] == "EXPIRED", "邮件禁用期间也必须清除到期义务内容"
    assert json.loads(after["facts_json"]) == {} and json.loads(after["media_json"]) == []
    mail = r.app.mail.ms.outbox_get(before["outbox_id"])
    assert mail["status"] == "DISCARDED" and mail["body_text"] == ""


async def test_depth_expiry_during_smtp_cleans_only_after_inflight_returns(rig_factory):
    r = rig_factory()
    r.store.patch_account("wx01", retention_days=2)
    await r.receive(text="B1 inflight expiry")
    materialize(r)
    before = r.obligations()[0]
    saved = r.smtp.send
    checked = []

    def expire_inflight(*args):
        assert not r.store.con.in_transaction
        assert r.app.mail.ms.outbox_get(before["outbox_id"])["status"] == "SENDING"
        r.clock.set_ms(before["expires_ms"])
        materialize(r)  # 真实过期清理必须识别SENDING，而不是把在途发送伪装为可取消。
        assert r.app.mail.ms.outbox_get(before["outbox_id"])["body_text"]
        checked.append(True)
        return saved(*args)

    r.smtp.send = expire_inflight
    await r.send()
    assert checked and len(r.smtp.sent) == 1
    after = r.obligations()[0]
    mail = r.app.mail.ms.outbox_get(before["outbox_id"])
    assert after["state"] == "EXPIRED" and json.loads(after["facts_json"]) == {}
    assert mail["status"] == "SENT" and mail["body_text"] == ""


async def test_depth_session_privacy_overrides_account_without_disabling_images(rig_factory, caplog):
    r = rig_factory()
    await r.receive(text="public earlier text")
    await r.send()
    r.store.con.execute("UPDATE sessions SET capture_text=0 WHERE id='wx01:peer-b1'")
    secret = "PRIVATESESSIONONLY"
    await r.receive(seq=2, image=True, text=secret)
    row = r.rows("messages", "ext_msg_id='peer-b1:2'")[0]
    assert row["text"] is None
    assert r.rows("messages", "ext_msg_id='peer-b1:1'")[0]["text"] == "public earlier text"
    assert r.store.con.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?", (secret,)).fetchone()[0] == 0
    await r.send()
    await r.ready()
    await r.send()
    assert len(r.smtp.sent) == 3 and attachments(r.smtp.sent[-1][2]) == [PNG]
    persisted = json.dumps(r.obligations() + r.rows("events_outbox") + r.rows("mail_outbox"), ensure_ascii=False)
    assert secret not in persisted and secret not in caplog.text
    assert "正文留痕：关" in mime(r.smtp.sent[-1][2]).get_body(preferencelist=("plain",)).get_content()


async def test_depth_late_original_uses_current_privacy_and_preserves_old_mail(rig_factory):
    r = rig_factory()
    secret = "PRIVATEBEFORETOGGLE"
    await r.receive(image=True, text=secret)
    await r.send()
    first = r.rows("mail_outbox")[0]
    assert secret in first["body_text"]
    r.store.patch_account("wx01", capture_text=False)
    await r.ready()
    await r.send()
    ob = originals(r)[0]
    assert secret not in ob["facts_json"]
    assert secret not in r.app.mail.ms.outbox_get(ob["outbox_id"])["body_text"]
    assert r.app.mail.ms.outbox_get(first["id"])["body_text"] == first["body_text"]
    assert len(r.smtp.sent) == 2 and attachments(r.smtp.sent[-1][2]) == [PNG]


async def test_depth_prepared_bytes_survive_file_disappearance_before_claim(rig_factory):
    r = rig_factory()
    await r.receive(image=True)
    await r.send()
    await r.ready()
    materialize(r)
    media = r.rows("media")[0]
    path = Path(r.app.media.abs_path(media["rel_path"]))
    called = []

    def remove_after_prepare():
        assert not r.store.con.in_transaction
        path.rename(path.with_suffix(".b1-after-prepare"))
        called.append(True)

    r.smtp.connect_login = remove_after_prepare
    await r.send()
    assert called and len(r.smtp.sent) == 2
    assert attachments(r.smtp.sent[-1][2]) == [PNG], "必须发送claim前已核验的字节，不重新按路径读丢附件"


async def test_depth_manual_resend_original_missing_file_cannot_be_sent_without_image(rig_factory):
    r = rig_factory()
    await r.receive(image=True)
    await r.send()
    await r.ready()
    await r.send()
    original = originals(r)[0]
    old = r.app.mail.ms.outbox_get(original["outbox_id"])
    assert old["status"] == "SENT"
    media = r.rows("media")[0]
    path = Path(r.app.media.abs_path(media["rel_path"]))
    path.rename(path.with_suffix(".b1-missing-for-resend"))
    oid = r.app.mail.sender.resend(old["id"])
    assert oid != old["id"]
    await r.send()
    assert len(r.smtp.sent) == 2, "人工重投的原图件也不能被MIME静默跳过附件后标SENT"
    assert r.app.mail.ms.outbox_get(oid)["status"] != "SENT"


async def test_depth_materialized_original_fingerprint_damage_blocks_before_smtp(rig_factory):
    r = rig_factory()
    await r.receive(image=True)
    await r.send()
    await r.ready()
    materialize(r)
    original = originals(r)[0]
    media = r.rows("media")[0]
    path = Path(r.app.media.abs_path(media["rel_path"]))
    path.write_bytes(PNG + b"unexpected-file-replacement")
    await r.send()
    assert len(r.smtp.sent) == 1
    assert originals(r)[0]["state"] == "BLOCKED"
    assert r.app.mail.ms.outbox_get(original["outbox_id"])["status"] == "DISCARDED"


@pytest.mark.parametrize("limit_kind", ["one_attachment", "total_mail"])
async def test_depth_oversize_original_fails_without_attachmentless_success(rig_factory, limit_kind):
    r = rig_factory()
    r.app.cfg.mail.outbound.max_attachment_mb = 1
    r.app.cfg.mail.outbound.max_mail_mb = 1
    refs = ["https://b1.invalid/large-a"]
    if limit_kind == "total_mail":
        refs.append("https://b1.invalid/large-b")
    await native_images(r, refs)
    await r.send()
    if limit_kind == "one_attachment":
        await ready_one(r, 0, PNG + b"a" * (1024 * 1024))
    else:
        await ready_one(r, 0, PNG + b"a" * 600_000)
        await r.send()
        assert len(r.smtp.sent) == 2
        await ready_one(r, 1, PNG + b"b" * 600_000)
    sent_before = len(r.smtp.sent)
    await r.send()
    last = originals(r)[-1]
    assert last["state"] == "FAILED" and last["reason"]
    assert last["outbox_id"] is None and len(r.smtp.sent) == sent_before


async def test_depth_new_app_reopen_keeps_materialized_identity_and_sends_once(rig_factory, tmp_path):
    """在真实临时SQLite文件上重新App.open，不能仅用内存对象继续冒充恢复。"""
    db = tmp_path / "reopen-materialized.db"
    first = rig_factory(db_path=db)
    await first.receive(text="B1 durable reopen")
    assert materialize(first) == 1
    obligation = first.obligations()[0]
    outbox = first.rows("mail_outbox")[0]
    first.store.close()
    reopened = rig_factory(db_path=db)
    await reopened.send()
    after = reopened.obligations()[0]
    assert len(reopened.smtp.sent) == len(reopened.obligations()) == len(reopened.rows("mail_outbox")) == 1
    for key in ("id", "notice_key", "version_key", "outbox_id", "expires_ms", "first_seen_ms"):
        assert after[key] == obligation[key]
    assert mime(reopened.smtp.sent[0][2])["Message-ID"] == outbox["rfc_message_id"]
    await reopened.send()
    assert len(reopened.smtp.sent) == 1
