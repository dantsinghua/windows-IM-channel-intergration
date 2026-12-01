"""B1 独立行为门：真实 App/三通道/Store/MediaStore，只替换外部边界。

依据 remediation-contract §3、design-gates §2、rulings、06 §2.4/2.9/2.13。
不模拟义务状态机，不直接造可发送义务，不改旧验收门。
"""
from __future__ import annotations

import json
import hashlib
import errno
import socket
import sqlite3
from dataclasses import dataclass, replace
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest

from conftest import Clock, FakeMainDb
from qtrade_agent.adapters.base import Account
from qtrade_agent.adapters.qidian.maindb import LocalSqliteMainDb
from qtrade_agent.adapters.qq.onebot import FakeOneBot
from qtrade_agent.adapters.wechat.client import FakeWeChatWinAgent
from qtrade_agent.adapters.wechat.poll import WechatAccountView
from qtrade_agent.app import AgentApp
from qtrade_agent.config import AgentConfig
from qtrade_agent.mail.backends import FakeImap, FakePop3, FakeSmtp
from qtrade_agent.maintenance import FakeDisk
from qtrade_agent.media import FakeDownloader, ref_key
from qtrade_agent.models import Message, Session
from qtrade_agent.runtime import FakeAdb, FakeContainers
from qtrade_agent.runtime.runtime import FakeFs
from qtrade_agent.vault_client import FakeVault
from qtrade_agent.webhook import FakeHttp


@pytest.fixture(autouse=True)
def forbid_real_connect(monkeypatch, tmp_path):
    """包括异常被产品吞掉的情况；socketpair 不涉及 connect，asyncio 可正常运行。"""
    violations = []

    def blocked(*args, **kwargs):
        violations.append("real network attempted")
        raise AssertionError("B1 forbids real connect/DNS")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setenv("XUNJIA_INSTITUTION_CONFIG", str(tmp_path / "absent-config.json"))
    yield
    assert not violations, "B1 隔离边界被触发（即使产品捕获异常也不得绿）"


@dataclass
class Rig:
    app: AgentApp
    clock: Clock
    native: FakeMainDb
    wa: FakeWeChatWinAgent
    ob: FakeOneBot
    smtp: FakeSmtp
    downloader: FakeDownloader
    qq_started: bool = False

    @property
    def store(self):
        return self.app.store

    async def receive(self, channel="wechat", *, seq=1, text="B1 payload", image=False, own=False):
        if channel == "wechat":
            self.wa.add_row(talker="peer-b1", seq=seq, content=text, ts_ms=self.clock(),
                            is_self=own, type=3 if image else 1,
                            **({"md5": "b1image"} if image else {}))
            await self.app.wechat_poller.poll(WechatAccountView("wx01", "running", "wxid_b1"))
        elif channel == "qidian":
            self.native.insert_text("900002", text, time_s=self.clock() // 1000, uniseq=1000+seq,
                                    issend=int(own))
            self.app.poller.poll_maindb(Account(id="qd01", channel="qidian", state="running", self_uid="900001"))
        else:
            if not self.qq_started:
                await self.app.adapters["qq"].start(Account(id="qq01", channel="qq", state="running", self_uid="900001"))
                self.qq_started = True
            event = dict(post_type="message_sent" if own else "message", self_id=900001,
                         message_type="private", user_id=900001 if own else 900002,
                         target_id=900002, message_id=seq, message_seq=seq, time=self.clock() // 1000,
                         sender={"user_id": 900001 if own else 900002, "nickname": "B1 fake"},
                         message=[{"type": "text", "data": {"text": text}}] +
                         ([{"type": "image", "data": {"file": "b1.png", "url": "https://b1.invalid/image"}}] if image else []))
            await self.app.adapters["qq"]._on_event_by_id("qq01", event)

    def rows(self, table, where="1=1", params=()):
        return [dict(r) for r in self.store.con.execute("SELECT * FROM " + table + " WHERE " + where, params)]

    def obligations(self):
        exists = self.store.con.execute("SELECT 1 FROM sqlite_master WHERE name='mail_delivery_obligation'").fetchone()
        assert exists, "合格消息已进入真实入口，但 B1 持久邮件义务表尚未实现"
        return self.rows("mail_delivery_obligation")

    async def send(self):
        await self.app.mail_outbound_tick()

    async def ready(self):
        ids = self.app.media.scan_messages()
        media = self.rows("media")
        assert media, "原生图片必须能进入真实 MediaStore"
        for row in media:
            self.downloader.blobs[ref_key(json.loads(row["origin_json"]))] = PNG
        for row in media:
            await self.app.media.fetch_into(row["id"], now_ms=self.clock())
        return ids


PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                    "0000000b49444154789c636000020000050001a5f645400000000049454e44ae426082")


@pytest.fixture
async def rig_factory(tmp_path):
    opened = []

    def create(*, capture_text=True, include_self=True, enabled_channels=None, only_groups=False, db_path=None):
        root = tmp_path / str(len(opened))
        root.mkdir()
        clock = Clock(start_ms=1_793_577_600_000)
        cfg = AgentConfig()
        cfg = replace(cfg, messages=replace(cfg.messages, capture_text=capture_text))
        cfg.mail.enabled = True
        cfg.mail.inbound.host = "imap.b1.invalid"
        cfg.mail.inbound.user = "collector@b1.invalid"
        cfg.mail.inbound.enabled = False
        cfg.mail.outbound.host = "smtp.b1.invalid"
        cfg.mail.outbound.user = "collector@b1.invalid"
        cfg.mail.outbound.recipients = ["sink@b1.invalid"]
        cfg.mail.outbound.include_self = include_self
        cfg.mail.outbound.only_groups = only_groups
        if enabled_channels is not None:
            cfg.mail.outbound.enabled_channels = enabled_channels
        native = FakeMainDb(str(root / "native.db"), self_uin="900001")
        native.insert_text("900002", "bootstrap baseline", time_s=clock() // 1000 - 10, uniseq=900)
        wa, smtp, downloader = FakeWeChatWinAgent(), FakeSmtp(), FakeDownloader()
        ob = FakeOneBot(self_id=900001, clock=clock)
        app = AgentApp(cfg, db_path=str(db_path) if db_path is not None else ":memory:", data_dir=str(root), clock=clock,
                       containers=FakeContainers(), adb=FakeAdb(), fs=FakeFs(), vault=FakeVault(),
                       winagent_transport=wa, winagent_base_url="http://wa.b1.invalid", winagent_token=wa.token,
                       qq_transport_factory=lambda acct: ob, maindb_factory=lambda uid, acct: LocalSqliteMainDb(native.path),
                       smtp_factory=lambda route: smtp, imap_factory=lambda route: FakeImap(),
                       pop3_factory=lambda route: FakePop3(), http=FakeHttp(), disk=FakeDisk(),
                       downloader=downloader, boot_poll_s=0).open()
        for aid, channel, uid in (("qd01", "qidian", "900001"), ("qq01", "qq", "900001"), ("wx01", "wechat", "wxid_b1")):
            app.store.ensure_account(aid, channel, state="running", self_uid=uid)
            app.store.upsert_runtime(aid, kind=app.store.RUNTIME_KIND[channel])
            app.store.set_desired_state(aid, "running")
        app.poller.poll_maindb(Account(id="qd01", channel="qidian", state="running", self_uid="900001"))
        r = Rig(app, clock, native, wa, ob, smtp, downloader)
        opened.append(r)
        return r

    yield create
    for r in reversed(opened):
        if r.qq_started:
            await r.app.adapters["qq"].close()
        r.store.close()


@pytest.mark.parametrize("channel", ["qidian", "wechat", "qq"])
async def test_real_app_three_channels_automatically_deliver_initial_mail(rig_factory, channel):
    r = rig_factory()
    await r.receive(channel)
    assert len(r.rows("messages")) == 1, "RED 前提：真实采集已落消息"
    assert len(r.rows("events_outbox", "event='message' AND target='ws'")) == 1, "RED 前提：真实事件正常"
    await r.send()
    assert len(r.smtp.sent) == 1, "消息/事件正常，但自动邮件为零；必须由真实 App 接线产生义务并调度"
    ob = r.obligations()
    assert len(ob) == 1 and ob[0]["version_key"] == "initial:1"
    assert ob[0]["state"] == "MATERIALIZED"
    source = [ob[0][key] for key in ("account_id", "native_uid", "identity_epoch", "channel", "native_session_id", "native_key")]
    assert ob[0]["notice_key"] == hashlib.sha256(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    mail = r.rows("mail_outbox")[0]
    mime = BytesParser(policy=policy.default).parsebytes(r.smtp.sent[0][2])
    assert mime.get_all("Message-ID") == [mail["rfc_message_id"]]
    assert ob[0]["outbox_id"] == mail["id"]
    assert ob[0]["ext_msg_id"] != ob[0]["local_message_id"] != mail["rfc_message_id"]
    body = mime.get_body(preferencelist=("plain",)).get_content()
    info = body.split("微信群聊消息通知", 1)[1]
    keys = [line.split("：", 1)[0] for line in info.splitlines() if "：" in line]
    assert keys == ["群聊", "消息序号", "昵称", "消息时间", "每日序号", "消息ID", "消息类型",
                    "文本消息内容", "图片/文件附件", "是否撤回"]
    assert "消息ID：" + ob[0]["ext_msg_id"] in info


def subscribe(r):
    for n in range(1, 4):
        r.store.con.execute("INSERT INTO webhooks(id,name,url,secret_ref,events_json,created_ms,updated_ms) "
                            "VALUES (?,?,?,?,?,?,?)", (f"b1-{n}", f"b1-{n}", "https://b1.invalid/hook",
                            "vault://webhook/b1", '["message"]', r.clock(), r.clock()))


@pytest.mark.parametrize("channel", ["qidian", "wechat", "qq"])
@pytest.mark.parametrize("fault", ["event", "webhook_2", "obligation"])
async def test_sql_failure_rolls_back_message_cursor_event_and_all_obligations(rig_factory, channel, fault):
    r = rig_factory()
    subscribe(r)
    if fault == "obligation":
        r.obligations()
        table, condition = "mail_delivery_obligation", "1=1"
    else:
        table = "events_outbox"
        condition = "NEW.event='message' AND NEW.target=" + ("'ws'" if fault == "event" else "'webhook:b1-2'")
    before = {t: r.rows(t) for t in ("messages", "sessions", "cursors")}
    r.store.con.execute(f"CREATE TRIGGER b1_fail BEFORE INSERT ON {table} WHEN {condition} "
                        "BEGIN SELECT RAISE(ABORT,'b1_atomic_failure'); END")
    try:
        await r.receive(channel)
    except sqlite3.IntegrityError as e:
        assert "b1_atomic_failure" in str(e)
    if channel == "wechat":
        read_state = r.app.wechat_poller.st("wx01")
        assert read_state.last_error == "wechat_read_ingest_failed"
        assert read_state.retry_attempts == 1
    after = {t: r.rows(t) for t in before}
    assert after == before, "故障后消息/会话/游标已推进：采集批没有同事务回滚"
    assert not r.rows("events_outbox", "event='message'")
    assert not r.rows("mail_outbox")
    assert not r.smtp.sent
    r.store.con.execute("DROP TRIGGER b1_fail")
    # 重读相同原生事实，必须恰好建立一次义务。
    if channel == "wechat":
        r.clock.set_ms(read_state.next_retry_ms)
        assert await r.app.wechat_poller.poll(WechatAccountView("wx01", "running", "wxid_b1")) == 1
    elif channel == "qidian":
        r.app.poller.poll_maindb(Account(id="qd01", channel="qidian", state="running", self_uid="900001"))
    else:
        await r.receive(channel)
    await r.send()
    assert len(r.obligations()) == len(r.smtp.sent) == 1
    assert len(r.rows("events_outbox", "event='message'")) == 4


async def test_media_fixture_uses_real_store_and_keeps_capture_text_independent(rig_factory):
    """保留行为控制组：不依赖新义务表，也不把媒体状态机换成假实现。"""
    r = rig_factory(capture_text=False)
    await r.receive(image=True, text="SECRET_BODY_B1")
    assert r.rows("messages")[0]["text"] is None
    await r.ready()
    media = r.rows("media")[0]
    assert media["status"] == "ready"
    assert r.app.media.read_file(media["id"]) == PNG
    assert json.loads(r.rows("messages")[0]["media_json"])[0]["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert r.downloader.calls


async def test_initial_does_not_wait_for_original_and_ready_creates_one_new_version(rig_factory):
    r = rig_factory()
    await r.receive(image=True)
    await r.send()
    assert len(r.smtp.sent) == 1, "缺原图时也必须先投初始 text/metadata 件"
    initial = r.rows("mail_outbox")[0]
    initial_ob = r.obligations()[0]
    assert initial_ob["version_key"] == "initial:1"
    await r.ready()
    await r.send()
    assert len(r.smtp.sent) == 2
    obs = r.obligations()
    original = next(o for o in obs if o["version_kind"] == "original")
    assert original["version_key"].startswith("original:")
    assert len(original["version_key"]) == len("original:") + 64
    assert original["notice_key"] == initial_ob["notice_key"]
    mail = r.rows("mail_outbox", "id=?", (original["outbox_id"],))[0]
    assert mail["rfc_message_id"] != initial["rfc_message_id"]
    assert mail["in_reply_to"] == initial["rfc_message_id"]
    assert initial["rfc_message_id"] in mail["references_hdr"]
    mime = BytesParser(policy=policy.default).parsebytes(r.smtp.sent[-1][2])
    assert [p.get_payload(decode=True) for p in mime.iter_attachments()] == [PNG]
    assert mime.get_all("Message-ID") == [mail["rfc_message_id"]]
    frozen = [(o["notice_key"], o["version_key"], o["outbox_id"], o["expires_ms"]) for o in obs]
    r.clock.advance(5000)
    await r.ready()
    m = r.rows("messages")[0]
    r.app.media.put_bytes(PNG, kind="image", origin={"ref": "same-native"}, message_id=m["id"])
    await r.send()
    assert len(r.smtp.sent) == 2, "重复 ready/已有字节复用不得产生同原图第二封"
    assert [(o["notice_key"], o["version_key"], o["outbox_id"], o["expires_ms"]) for o in r.obligations()] == frozen


async def test_ready_and_original_obligation_are_atomic(rig_factory):
    r = rig_factory()
    await r.receive(image=True)
    r.obligations()
    r.app.media.scan_messages()
    before = r.rows("messages")[0]["media_json"]
    r.store.con.execute("CREATE TRIGGER b1_fail_original BEFORE INSERT ON mail_delivery_obligation "
                        "WHEN NEW.version_kind='original' BEGIN SELECT RAISE(ABORT,'b1_original_failure'); END")
    try:
        await r.ready()
    except sqlite3.IntegrityError as e:
        assert "b1_original_failure" in str(e)
    assert r.rows("messages")[0]["media_json"] == before
    assert not r.rows("media", "status='ready'"), "ready 不能领先 original 义务提交"
    assert not r.rows("mail_delivery_obligation", "version_kind='original'")


async def test_second_message_failure_rolls_back_entire_wechat_batch(rig_factory):
    r = rig_factory()
    r.wa.add_row(talker="peer-b1", seq=1, content="first", ts_ms=r.clock())
    r.wa.add_row(talker="peer-b1", seq=2, content="second", ts_ms=r.clock())
    r.store.con.execute("CREATE TRIGGER b1_second_message BEFORE INSERT ON messages "
                        "WHEN NEW.ext_msg_id='peer-b1:2' BEGIN SELECT RAISE(ABORT,'b1_second'); END")
    assert await r.app.wechat_poller.poll(WechatAccountView("wx01", "running", "wxid_b1")) == 0
    read_state = r.app.wechat_poller.st("wx01")
    assert read_state.last_error == "wechat_read_ingest_failed"
    assert read_state.retry_attempts == 1
    assert not r.rows("messages") and not r.rows("sessions")
    assert not r.rows("cursors", "owner='wx01'")
    assert not r.rows("events_outbox", "event='message'")
    assert not r.rows("mail_outbox")


async def test_materialization_checkpoint_failure_leaves_no_orphan_outbox(rig_factory):
    r = rig_factory()
    await r.receive()
    before = r.obligations()
    r.store.con.execute("CREATE TRIGGER b1_checkpoint BEFORE UPDATE ON mail_delivery_obligation "
                        "WHEN NEW.outbox_id IS NOT NULL AND OLD.outbox_id IS NULL "
                        "BEGIN SELECT RAISE(ABORT,'b1_checkpoint_failure'); END")
    try:
        await r.send()
    except sqlite3.IntegrityError as e:
        assert "b1_checkpoint_failure" in str(e)
    assert r.obligations() == before
    assert not r.rows("mail_outbox") and not r.smtp.sent
    r.store.con.execute("DROP TRIGGER b1_checkpoint")
    await r.send()
    assert len(r.rows("mail_outbox")) == len(r.smtp.sent) == 1


@pytest.mark.parametrize("gate", ["disabled_channel", "only_groups", "include_self", "no_route"])
async def test_policy_gate_records_suppression_without_sending(rig_factory, gate):
    r = rig_factory(enabled_channels=["qq"] if gate == "disabled_channel" else None,
                    only_groups=gate == "only_groups", include_self=gate != "include_self")
    if gate == "no_route":
        r.store.con.execute("UPDATE mail_routes SET enabled=0")
        r.app.mail.reload()
    await r.receive(own=gate == "include_self")
    await r.send()
    obs = r.obligations()
    assert len(obs) == 1 and obs[0]["state"] == "SUPPRESSED" and obs[0]["reason"]
    assert not r.rows("mail_outbox") and not r.smtp.sent


@pytest.mark.parametrize("state", ["SENDING", "UNCONFIRMED", "FAILED"])
async def test_unconfirmed_outgoing_never_creates_sendable_obligation(rig_factory, state):
    r = rig_factory()
    msg = Message(account_id="wx01", channel="wechat", session=Session("wx01", "peer-b1", "private"),
                  dir="out", type="text", text="not confirmed", ts_ms=r.clock(), source="ui", self=True,
                  state="SENDING", trace_id="b1-unconfirmed-trace")
    r.store.ingest(msg)
    if state != "SENDING":
        r.store.mark_out_state(msg.id, state)
    await r.send()
    assert r.rows("messages")[0]["state"] == state
    assert not r.rows("mail_outbox") and not r.smtp.sent
    assert all(o["state"] == "SUPPRESSED" for o in r.obligations())


async def test_privacy_redacts_body_summary_reply_but_original_still_delivers(rig_factory, caplog):
    r = rig_factory(capture_text=False)
    secret = "PRIVATE_B1_body_and_summary"
    await r.receive(image=True, text=secret)
    assert secret not in json.dumps(r.rows("events_outbox"), ensure_ascii=False), "事件必须使用正文脱敏后的事实"
    await r.send()
    await r.ready()
    await r.send()
    assert len(r.smtp.sent) == 2
    serialized = json.dumps(r.obligations() + r.rows("mail_outbox") + r.rows("events_outbox"), ensure_ascii=False)
    assert secret not in serialized and secret not in caplog.text
    assert r.rows("messages")[0]["text"] is None
    for _, _, wire in r.smtp.sent:
        mime = BytesParser(policy=policy.default).parsebytes(wire)
        assert secret not in str(mime["Subject"])
        body = mime.get_body(preferencelist=("plain",)).get_content()
        assert secret not in body and "正文留痕" in body and "关" in body
    assert list(BytesParser(policy=policy.default).parsebytes(r.smtp.sent[-1][2]).iter_attachments())


@pytest.mark.parametrize("mutation", ["disable", "recipient", "delete"])
async def test_frozen_route_change_blocks_without_fallback(rig_factory, mutation):
    r = rig_factory()
    await r.receive()
    old = r.obligations()[0]
    assert old["route_id"] is not None and old["route_snapshot_json"]
    if mutation == "delete":
        r.store.con.execute("DELETE FROM mail_routes WHERE id=?", (old["route_id"],))
    elif mutation == "disable":
        r.store.con.execute("UPDATE mail_routes SET enabled=0 WHERE id=?", (old["route_id"],))
    else:
        r.store.con.execute("UPDATE mail_routes SET outbound_json=json_set(outbound_json,'$.to',json(?)) WHERE id=?",
                            ('["other@b1.invalid"]', old["route_id"]))
    r.app.mail.reload()
    await r.send()
    assert not r.smtp.sent
    assert r.obligations()[0]["state"] == "BLOCKED"
    assert r.obligations()[0]["route_snapshot_json"] == old["route_snapshot_json"]


async def test_same_version_retry_retains_rfc_and_body(rig_factory):
    r = rig_factory()
    r.smtp.fail_times = 1
    await r.receive()
    await r.send()
    rows = r.rows("mail_outbox")
    assert len(rows) == 1 and rows[0]["status"] == "RETRY"
    first = rows[0]
    r.clock.set_ms(first["next_attempt_ms"])
    await r.send()
    final = r.rows("mail_outbox")[0]
    assert len(r.smtp.sent) == 1 and final["status"] == "SENT"
    for key in ("id", "rfc_message_id", "subject", "body_text", "body_html", "attachments_json", "dedup_key"):
        assert final[key] == first[key]
    assert len(r.obligations()) == 1


async def test_smtp_interruption_is_unknown_and_never_automatically_resent(rig_factory):
    r = rig_factory()
    await r.receive()

    class PowerLoss(BaseException):
        pass

    def interrupted(*args):
        raise PowerLoss()

    real_fake_send = r.smtp.send
    r.smtp.send = interrupted
    with pytest.raises(PowerLoss):
        await r.send()
    assert r.rows("mail_outbox")[0]["status"] == "SENDING"
    r.app.mail.ms.recover_interrupted_sends()
    r.smtp.send = real_fake_send
    await r.send()
    assert not r.smtp.sent
    assert len(r.rows("mail_outbox")) == 1
    assert r.rows("mail_outbox")[0]["last_error"] == "smtp_outcome_unknown"


async def test_canonical_local_id_rebinding_does_not_duplicate_native_mail(rig_factory):
    r = rig_factory()
    await r.receive(own=True, text="canonical body")
    native = r.rows("messages")[0]
    await r.send()
    before_mail = r.rows("mail_outbox")
    target = Message(account_id="wx01", channel="wechat", session=Session("wx01", "peer-b1", "private"),
                     dir="out", type="text", text="canonical body", ts_ms=r.clock()-600_000,
                     source="ui", self=True, state="SENDING", trace_id="b1-canonical-trace")
    r.store.ingest(target)
    r.store.mark_out_state(target.id, "UNCONFIRMED")
    from qtrade_agent.adapters.wechat.normalize import to_message
    msg = to_message("wx01", r.wa.rows[0], self_uid="wxid_b1")
    msg._native_account_uid = "wxid_b1"
    result = r.store.bind_wechat_readback("b1-canonical-trace", msg, now_ms=r.clock())
    assert result == target.id and result != native["id"], "必须真正完成 canonical 换行"
    assert len(r.rows("messages")) == 1
    assert len(before_mail) == 1, "canonical 前原生行必须已投初始件"
    await r.send()
    obs = r.obligations()
    assert len(obs) == 1 and obs[0]["local_message_id"] == target.id
    assert obs[0]["ext_msg_id"] == native["ext_msg_id"]
    assert len(r.rows("mail_outbox")) == len(r.smtp.sent) == 1
    after_mail = r.rows("mail_outbox")[0]
    for key in ("id", "rfc_message_id", "subject", "body_text", "attachments_json"):
        assert after_mail[key] == before_mail[0][key]


async def test_account_epoch_change_does_not_recreate_old_initial_version(rig_factory):
    r = rig_factory()
    await r.receive("qidian")
    await r.send()
    old = r.obligations()[0]
    assert r.store.observe_qidian_identity("qd01", "900001", "900003", now_ms=r.clock())
    await r.send()
    assert len(r.obligations()) == 1 and len(r.smtp.sent) == 1
    current = r.obligations()[0]
    for key in ("notice_key", "version_key", "native_uid", "identity_epoch", "outbox_id", "expires_ms"):
        assert current[key] == old[key]


async def test_72_hour_event_cleanup_preserves_slow_original_obligation(rig_factory):
    r = rig_factory()
    subscribe(r)
    await r.receive(image=True)
    await r.send()
    old = r.obligations()[0]
    r.clock.advance(73 * 3600_000)
    r.store.purge_outbox_ws(r.clock() - 72 * 3600_000)
    r.app.maintenance.cleanup_once(now_ms=r.clock())
    assert not r.rows("events_outbox", "event='message'")
    assert r.obligations()[0]["expires_ms"] == old["expires_ms"]
    await r.ready()
    await r.send()
    assert len(r.smtp.sent) == 2
    assert {o["version_kind"] for o in r.obligations()} == {"initial", "original"}


async def test_actual_expiry_stops_retry_and_does_not_extend_on_ready(rig_factory):
    r = rig_factory()
    r.store.patch_account("wx01", retention_days=2)
    await r.receive(image=True)
    obs = r.obligations()
    expires = obs[0]["expires_ms"]
    assert expires == obs[0]["source_ts_ms"] + 2 * 86400_000
    r.clock.set_ms(expires)
    await r.ready()
    await r.send()
    assert not r.smtp.sent
    expired = r.obligations()
    assert expired, "内容到期但 30 天证据期未到，必须保留去重证据"
    for ob in expired:
        assert ob["expires_ms"] <= expires
        assert ob["state"] == "EXPIRED"
        assert ob["reason"] and json.loads(ob["facts_json"]) in ({}, [])
        assert json.loads(ob["media_json"]) == []
    r.clock.advance(10_000)
    await r.send()
    assert not r.smtp.sent


@pytest.mark.parametrize("damage", ["missing", "changed", "permission"])
async def test_original_unreadable_bytes_never_become_successful_attachmentless_mail(rig_factory, monkeypatch, damage):
    r = rig_factory()
    await r.receive(image=True)
    await r.send()
    assert len(r.smtp.sent) == 1
    await r.ready()
    media = r.rows("media")[0]
    path = Path(r.app.media.abs_path(media["rel_path"]))
    if damage == "missing":
        path.unlink()  # 仅本用例 tmp_path 内已核定的合成媒体。
    elif damage == "changed":
        path.write_bytes(b"incorrect fingerprint")
    else:
        import builtins
        original_open = builtins.open

        def denied(file, *args, **kwargs):
            if str(file) == str(path):
                raise PermissionError(errno.EACCES, "B1 permission denied")
            return original_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", denied)
    await r.send()
    assert len(r.smtp.sent) == 1, "缺图/坏指纹/无权限的 original 不能作为无附件成功邮件发出"
    original = next(o for o in r.obligations() if o["version_kind"] == "original")
    assert original["state"] in {"WAIT_MEDIA", "BLOCKED", "FAILED"}
    assert original["reason"]


async def test_invalid_fk_is_not_swallowed_as_dedup(rig_factory):
    r = rig_factory()
    with pytest.raises(sqlite3.IntegrityError):
        r.app.mail.ms.outbox_enqueue(kind="message", route_id=987654321,
            to_addrs="sink@b1.invalid", subject="B1", body_text="body", rfc_message_id="<b1-fk@b1.invalid>",
            dedup_key="b1-invalid-fk", template_version="v1")
    assert not r.rows("mail_outbox")


async def test_revoke_discards_unclaimed_versions_and_ready_cannot_revive_them(rig_factory):
    r = rig_factory()
    await r.receive("qq", image=True)
    r.obligations()
    # 先物化成 RETRY，尚未跨过下一次 claim 边界。
    r.smtp.fail_times = 1
    await r.send()
    initial = r.rows("mail_outbox")[0]
    assert initial["status"] == "RETRY"
    await r.app.adapters["qq"]._on_event_by_id("qq01", dict(post_type="notice", notice_type="friend_recall",
        self_id=900001, user_id=900002, message_id=1, operator_id=900002, time=r.clock() // 1000))
    assert r.rows("messages")[0]["revoked"] == 1
    assert r.rows("mail_outbox", "id=?", (initial["id"],))[0]["status"] == "DISCARDED"
    await r.send()
    obs = r.obligations()
    assert {o["version_key"] for o in obs} == {"initial:1", "revoke:1"}
    assert len(r.smtp.sent) == 1
    revoke = next(o for o in obs if o["version_kind"] == "revoke")
    mail = r.rows("mail_outbox", "id=?", (revoke["outbox_id"],))[0]
    assert mail["rfc_message_id"] != initial["rfc_message_id"]
    assert initial["rfc_message_id"] in mail["references_hdr"]
    await r.ready()
    await r.send()
    assert len(r.smtp.sent) == 1, "撤回后原图就绪不能复活已抑制信息版本"


async def test_postcommit_broadcast_failure_keeps_recoverable_obligation(rig_factory, monkeypatch):
    r = rig_factory()
    subscribe(r)
    observations = []

    def lost_broadcast(frame):
        if frame.get("event") == "message":
            observations.append(r.store.con.in_transaction)
            raise RuntimeError("b1_broadcast_lost")

    monkeypatch.setattr(r.app.events._queue, "put_nowait", lost_broadcast)
    try:
        await r.receive()
    except RuntimeError as e:
        assert str(e) == "b1_broadcast_lost"
    assert observations and not any(observations), "内存广播必须在提交后"
    assert len(r.rows("messages")) == 1
    assert len(r.rows("events_outbox", "event='message'")) == 4
    assert len(r.obligations()) == 1
    await r.send()
    assert len(r.smtp.sent) == 1
    await r.app.wechat_poller.poll(WechatAccountView("wx01", "running", "wxid_b1"))
    await r.send()
    assert len(r.smtp.sent) == 1


@pytest.mark.parametrize("scope", ["channel", "account", "session"])
async def test_route_owner_hierarchy_and_session_override_are_preserved(rig_factory, scope):
    r = rig_factory()
    base = r.rows("mail_routes")[0]
    inbound, outbound = json.loads(base["inbound_json"]), json.loads(base["outbound_json"])
    channel_route = {**outbound, "to": ["channel@b1.invalid"]}
    r.app.mail.ms.route_upsert(channel="wechat", account_id=None, inbound_json=inbound, outbound_json=channel_route)
    if scope in {"account", "session"}:
        account_route = {**outbound, "to": ["account@b1.invalid"]}
        if scope == "session":
            account_route["session_overrides"] = [{"session_id": "wx01:peer-b1", "to": ["session@b1.invalid"], "cc": []}]
        r.app.mail.ms.route_upsert(channel="wechat", account_id="wx01", inbound_json=inbound, outbound_json=account_route)
    r.app.mail.reload()
    await r.receive()
    await r.send()
    assert len(r.smtp.sent) == 1
    assert r.smtp.sent[0][1] == [scope + "@b1.invalid"]
    assert len(r.obligations()) == 1


async def test_password_rotation_does_not_change_business_version(rig_factory):
    r = rig_factory()
    await r.receive()
    before = r.obligations()[0]
    r.store.con.execute("UPDATE mail_routes SET outbound_json=json_set(outbound_json,'$.secret_ref',?) WHERE id=?",
                        ("vault://mail/rotated-b1", before["route_id"]))
    r.app.mail.reload()
    await r.send()
    assert len(r.smtp.sent) == 1
    after = r.obligations()[0]
    assert (after["notice_key"], after["version_key"], after["route_revision"]) == (
        before["notice_key"], before["version_key"], before["route_revision"])


async def test_second_obligation_failure_rolls_back_entire_batch(rig_factory):
    r = rig_factory()
    r.obligations()
    r.store.con.execute("CREATE TRIGGER b1_second_obligation BEFORE INSERT ON mail_delivery_obligation "
                        "WHEN (SELECT count(*) FROM mail_delivery_obligation)=1 "
                        "BEGIN SELECT RAISE(ABORT,'b1_second_obligation'); END")
    r.wa.add_row(talker="peer-b1", seq=1, content="one", ts_ms=r.clock())
    r.wa.add_row(talker="peer-b1", seq=2, content="two", ts_ms=r.clock())
    try:
        await r.app.wechat_poller.poll(WechatAccountView("wx01", "running", "wxid_b1"))
    except sqlite3.IntegrityError as e:
        assert "b1_second_obligation" in str(e)
    assert not r.rows("messages") and not r.rows("sessions")
    assert not r.rows("cursors", "owner='wx01'")
    assert not r.rows("events_outbox", "event='message'")
    assert not r.obligations()


async def test_terminal_manual_resend_gets_new_rfc_and_preserves_parent_chain(rig_factory):
    r = rig_factory()
    await r.receive(image=True)
    await r.send()
    await r.ready()
    await r.send()
    original = next(o for o in r.obligations() if o["version_kind"] == "original")
    before = r.app.mail.ms.outbox_get(original["outbox_id"])
    assert before["status"] == "SENT" and before["in_reply_to"]
    oid = r.app.mail.sender.resend(before["id"])
    after = r.app.mail.ms.outbox_get(oid)
    assert oid != before["id"] and after["rfc_message_id"] != before["rfc_message_id"]
    assert before["in_reply_to"] in after["references_hdr"]
    assert after["in_reply_to"] == before["in_reply_to"]


async def test_disk_full_during_original_file_write_does_not_mark_ready(rig_factory, monkeypatch):
    r = rig_factory()
    await r.receive(image=True)
    r.app.media.scan_messages()
    before = r.rows("messages")[0]["media_json"]

    def disk_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "B1 isolated disk full")

    monkeypatch.setattr(r.app.media, "_write_file", disk_full)
    from qtrade_agent.maintenance import DiskFullError
    with pytest.raises((OSError, DiskFullError)):
        await r.ready()
    assert not r.rows("media", "status='ready'")
    assert r.rows("messages")[0]["media_json"] == before
    assert not r.rows("mail_outbox")


async def test_qq_native_key_reuse_over_one_hour_uses_persisted_family_identity(rig_factory):
    r = rig_factory()
    await r.receive("qq", seq=1)
    r.clock.advance(3602_000)
    await r.receive("qq", seq=1, text="new native reuse")
    messages = r.rows("messages")
    assert len(messages) == 2 and len({m["ext_msg_id"] for m in messages}) == 2
    await r.send()
    obs = r.obligations()
    assert len(obs) == 2
    assert {o["native_key"] for o in obs} == {m["ext_msg_id"] for m in messages}
    assert {o["version_key"] for o in obs} == {"initial:1"}
    assert len({o["notice_key"] for o in obs}) == len(r.smtp.sent) == 2


async def test_initial_ready_attachment_set_does_not_get_a_duplicate_original(rig_factory):
    r = rig_factory()
    media = r.app.media.put_bytes(PNG, kind="image", origin={"ref": "original-native-b1"})
    msg = Message(account_id="qq01", channel="qq", session=Session("qq01", "900002", "private"),
                  dir="in", type="image", text="ready initial", ts_ms=r.clock(), source="onebot",
                  ext_msg_id="900002:51", media=[{"kind": "image", "ref": "original-native-b1",
                      "media_id": media["media_id"], "sha256": media["sha256"], "size": len(PNG),
                      "mime": media["mime"], "state": "ready"}])
    # 建立真实 QQ session 后，通过原生入口的共同 _ingest 接受已备齐媒体事实。
    await r.app.adapters["qq"].start(Account(id="qq01", channel="qq", state="running", self_uid="900001"))
    r.qq_started = True
    await r.app.adapters["qq"]._ingest(r.app.adapters["qq"]._sessions["qq01"], msg)
    await r.send()
    assert len(r.smtp.sent) == 1
    assert [p.get_payload(decode=True) for p in BytesParser(policy=policy.default).parsebytes(r.smtp.sent[0][2]).iter_attachments()] == [PNG]
    r.app.media.put_bytes(PNG, kind="image", origin={"ref": "original-native-b1"}, message_id=msg.id)
    await r.send()
    assert len(r.smtp.sent) == 1
    assert {o["version_key"] for o in r.obligations()} == {"initial:1"}


async def test_qidian_reply_and_summary_privacy_use_persisted_sanitized_facts(rig_factory, caplog):
    # 复用既有独立验收的合成 Java 字节夹具；不导入任何实现方测试或状态机替身。
    from test_spec_qidian_reply import build_info, ext_reply, ok_values
    from conftest import table_name
    r = rig_factory(capture_text=False)
    body, quoted = "B1_PRIVATE_BODY", "B1_PRIVATE_QUOTED"
    rid = r.native.insert("900002", group=False, time_s=r.clock() // 1000, msgtype=-1049,
                          msgdata=body.encode(), uniseq=1001)
    with sqlite3.connect(r.native.path) as c:
        table = table_name("900002", False)
        c.execute(f'ALTER TABLE "{table}" ADD COLUMN extStr BLOB')
        c.execute(f'UPDATE "{table}" SET extStr=? WHERE _id=?',
                  (ext_reply(build_info(ok_values(mSourceMsgText=quoted))), rid))
    r.app.poller.poll_maindb(Account(id="qd01", channel="qidian", state="running", self_uid="900001"))
    row = r.rows("messages")[0]
    assert row["text"] is None
    assert json.loads(row["reply_json"])["text"] is None
    events = json.dumps(r.rows("events_outbox"), ensure_ascii=False)
    assert body not in events and quoted not in events, "已脱敏库行不能在事件中重新泄露正文/引用"
    await r.send()
    serialized = json.dumps(r.rows("events_outbox") + r.rows("mail_outbox") + r.obligations(), ensure_ascii=False)
    assert body not in serialized and quoted not in serialized, "事件/模板必须使用已脱敏的落库事实"
    assert body not in caplog.text and quoted not in caplog.text
    assert len(r.smtp.sent) == 1


async def test_original_path_escape_is_blocked_before_private_file_read(rig_factory, tmp_path, monkeypatch):
    import builtins
    import io
    r = rig_factory()
    await r.receive(image=True)
    await r.send()
    await r.ready()
    r.obligations()
    escaped = tmp_path / "private-outside-media.png"
    escaped.write_bytes(PNG)
    media = r.rows("media")[0]
    r.store.con.execute("UPDATE media SET rel_path=? WHERE id=?", (str(escaped), media["id"]))
    reads = []
    for module in (builtins, io):
        saved = module.open

        def guarded(file, *args, _saved=saved, **kwargs):
            if str(file) == str(escaped):
                reads.append(str(file))
                raise PermissionError("B1 outside allowed media root")
            return _saved(file, *args, **kwargs)

        monkeypatch.setattr(module, "open", guarded)
    await r.send()
    assert not reads, "越界路径应先被拒绝，不能尝试读取后再吞权限异常"
    assert len(r.smtp.sent) == 1
    original = next(o for o in r.obligations() if o["version_kind"] == "original")
    assert original["state"] in {"BLOCKED", "FAILED"} and original["reason"]


async def test_revoke_during_smtp_does_not_misreport_claimed_mail_as_discarded(rig_factory):
    import asyncio
    r = rig_factory()
    await r.receive("qq")
    r.obligations()
    observed = []
    saved = r.smtp.send

    def revoke_after_claim(*args):
        row = r.rows("mail_outbox")[0]
        assert row["status"] == "SENDING" and not r.store.con.in_transaction
        asyncio.run(r.app.adapters["qq"]._on_event_by_id("qq01", dict(post_type="notice", notice_type="friend_recall",
            self_id=900001, user_id=900002, message_id=1, operator_id=900002, time=r.clock() // 1000)))
        observed.append(r.rows("mail_outbox", "id=?", (row["id"],))[0]["status"])
        return saved(*args)

    r.smtp.send = revoke_after_claim
    await r.send()
    r.smtp.send = saved
    assert observed == ["SENDING"]
    assert r.rows("mail_outbox")[0]["status"] == "SENT"
    await r.send()
    assert len(r.smtp.sent) == 2
    assert {o["version_key"] for o in r.obligations()} == {"initial:1", "revoke:1"}


async def test_missing_trusted_uid_rejects_entire_inbound_batch(rig_factory):
    r = rig_factory()
    r.store.con.execute("UPDATE accounts SET self_uid=NULL WHERE id='wx01'")
    r.wa.add_row(talker="peer-b1", seq=1, content="no identity", ts_ms=r.clock())
    try:
        await r.app.wechat_poller.poll(WechatAccountView("wx01", "running", None))
    except ValueError as e:
        assert str(e)
    assert not r.rows("messages"), "缺可信 UID 的入向不能提交后再用 localID 补造邮件身份"
    assert not r.rows("cursors", "owner='wx01'")
    assert not r.rows("events_outbox", "event='message'")
    assert not r.rows("mail_outbox")


async def test_account_capture_text_override_preserves_media_and_blocks_body(rig_factory):
    r = rig_factory()
    r.store.patch_account("wx01", capture_text=False)
    await r.receive(image=True, text="PRIVATE_ACCOUNT_BODY_B1")
    assert r.rows("messages")[0]["text"] is None, "账号关闭正文必须覆盖全局默认开启"
    await r.ready()
    assert r.rows("media")[0]["status"] == "ready"
    await r.send()
    serialized = json.dumps(r.obligations() + r.rows("mail_outbox") + r.rows("events_outbox"), ensure_ascii=False)
    assert "PRIVATE_ACCOUNT_BODY_B1" not in serialized
