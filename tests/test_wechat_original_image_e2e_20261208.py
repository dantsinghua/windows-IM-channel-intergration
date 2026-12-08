"""微信清晰原图/高清图采集全链路正反例回归(轮询游标隔离、缩略图拒冒认、写盘竞态重试、待补图优先刷新、回填自愈、双通道透传)。"""
from __future__ import annotations

import base64
from dataclasses import replace
from email import policy
from email.parser import BytesParser
import hashlib
import json
from types import SimpleNamespace

import pytest

from conftest import Clock, FakeMainDb
from qtrade_agent.adapters.base import Account
from qtrade_agent.adapters.qidian.maindb import LocalSqliteMainDb
from qtrade_agent.adapters.qq.onebot import FakeOneBot
from qtrade_agent.adapters.wechat import CURSOR_PREFIX, WechatAccountView
from qtrade_agent.adapters.wechat.client import FakeWeChatWinAgent
from qtrade_agent.adapters.wechat.normalize import to_message
from qtrade_agent.app import AgentApp
from qtrade_agent.config import AgentConfig
from qtrade_agent.events import Events
from qtrade_agent.mail.backends import FakeImap, FakePop3, FakeSmtp
from qtrade_agent.maintenance import FakeDisk
from qtrade_agent.media import MediaStore, UrllibDownloader, ref_key, winagent_media_error
from qtrade_agent.models import Message, Session
from qtrade_agent.ossbox.capture import WechatCaptureProducer
from qtrade_agent.ossbox.images import pick_original_image
from qtrade_agent.runtime import FakeAdb, FakeContainers
from qtrade_agent.runtime.runtime import FakeFs
from qtrade_agent.store import Store
from qtrade_agent.vault_client import FakeVault
from qtrade_agent.webhook import FakeHttp
from relay.gateway_paths import CHUNK_BYTES
from relay.protocol import Binding
from tests.test_wechat_capture_contract_20261027 import Adapter, GROUP, NOW, UID, grant, ready
from tests.test_wechat_rig import make_wechat_rig

PNG_HD = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000b49444154789c636000020000050001a5f645400000000049454e44ae426082"
)
JPEG_ORIG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00synthetic-clear-original"


def _error_bytes(reason: str, *, retryable: bool | None = None) -> bytes:
    err: dict[str, object] = {"code": "NOT_READY", "reason": reason, "message": reason}
    if retryable is not None:
        err["retryable"] = retryable
    return json.dumps({"ok": False, "error": err}).encode("utf-8")


@pytest.mark.parametrize(
    "status,reason,retryable_flag,expected_retryable",
    [
        (503, "wechat_media_thumbnail_only", True, True),
        (503, "wechat_media_write_incomplete", True, True),
        (404, "wechat_media_not_found", None, True),
        (503, "wechat_media_read_failed", True, True),
        (503, "wechat_media_invalid_image", False, False),
        (503, "wechat_media_identity_changed", True, False),
        (400, "wechat_media_path_escape", False, False),
    ],
)
def test_winagent_media_error_classifies_transient_vs_permanent_reasons(
    status, reason, retryable_flag, expected_retryable
):
    err = winagent_media_error(status, _error_bytes(reason, retryable=retryable_flag))
    assert err.reason == reason
    assert err.retryable is expected_retryable


async def test_mediastore_waits_out_thumbnail_and_write_race_then_persists_hd_quality(tmp_path):
    """正反例:仅缩略图与写盘未完均保持未就绪重试并记录 thumb 诊断,待高清图到达后落盘并把 quality='hd' 写回消息与媒体表。"""
    clock = [1_793_000_000_000]
    store = Store(":memory:", clock=lambda: clock[0]).open()
    try:
        store.ensure_account("wx01", "wechat", state="running", self_uid=UID)
        row = {
            "talker": GROUP,
            "seq": 11,
            "type": 3,
            "time": clock[0] // 1000,
            "isSelf": False,
            "content": "",
            "contents": {"md5": "a1" * 16, "path": "msg\\attach\\b2\\2026-12\\Img\\c3"},
        }
        msg = to_message("wx01", row, self_uid=UID)
        store.ingest(msg, now_ms=clock[0])

        responses = [
            (503, {}, _error_bytes("wechat_media_thumbnail_only", retryable=True)),
            (503, {}, _error_bytes("wechat_media_write_incomplete", retryable=True)),
            (200, {"X-WeChat-Image-Quality": "hd", "Content-Type": "image/png"}, PNG_HD),
        ]

        async def wa_media(path: str):
            status, headers, raw = responses.pop(0)
            if status != 200:
                raise winagent_media_error(status, raw)
            return raw, headers.get("X-WeChat-Image-Quality")

        dl = UrllibDownloader(wa_media=wa_media)
        media = MediaStore(store, media_dir=str(tmp_path / "media"), downloader=dl, clock=lambda: clock[0])
        [mid] = media.scan_messages()

        # 第 1 次: 仅 _t.dat 缩略图 -> 不落 ready, 标记 thumb 且可重试
        await media.fetch_eager()
        r1 = media.get(mid)
        assert r1["status"] == "failed" and r1["fail_reason"] == "wechat_media_thumbnail_only"
        assert r1["next_attempt_ms"] > clock[0]
        assert json.loads(r1["origin_json"])["quality"] == "thumb"

        # 第 2 次: .dat/_h.dat 正在写盘 -> 继续排队重试
        clock[0] = r1["next_attempt_ms"]
        await media.fetch_eager()
        r2 = media.get(mid)
        assert r2["status"] == "failed" and r2["fail_reason"] == "wechat_media_write_incomplete"
        assert r2["next_attempt_ms"] > clock[0]

        # 第 3 次: _h.dat 写完 -> 落盘标 ready 且携带 quality='hd'
        clock[0] = r2["next_attempt_ms"]
        await media.fetch_eager()
        r3 = media.get(mid)
        assert r3["status"] == "ready" and r3["fail_reason"] is None
        assert json.loads(r3["origin_json"])["quality"] == "hd"
        linked = json.loads(store.get_message(msg.id)["media_json"])
        assert linked[0]["state"] == "ready" and linked[0]["quality"] == "hd"
        assert media.read_file(mid) == PNG_HD
    finally:
        store.close()


async def test_single_session_fast_poll_does_not_skip_concurrent_group_quote_image(tmp_path):
    """关键反例修复:单会话 only_sessions 快速确认推进局部 seq=12 时,绝不能跳过并发到达的另一报价群 seq=10 原图消息。"""
    rig = make_wechat_rig(tmp_path)
    acct = WechatAccountView("wx01", "running", "wxid_demo01", "演示号")
    try:
        # 首次吃空账号即为单会话快读(极端冷启动边界):不能把全局水位推高到 3
        rig.fake.add_row(talker="confirm_room@chatroom", content="首条出向", seq=3, ts_ms=1_758_240_000_000, is_self=True)
        rig.fake.add_row(talker="quote_room@chatroom", content="早盘文本报价", seq=2, ts_ms=1_758_240_000_000)
        assert await rig.poller.poll(acct, only_sessions=["confirm_room@chatroom"]) == 1
        assert rig.poller.account_seq("wx01") == 0

        # 随后首轮全量轮询必须从 0 补齐 quote_room@seq=2
        assert await rig.poller.poll(acct) == 1
        assert rig.poller.account_seq("wx01") == 3

        # 正常运行期:quote_room 收到 seq=10 图片报价,同时 confirm_room 触发单会话快读推到 seq=12
        rig.fake.add_row(
            talker="quote_room@chatroom",
            content="",
            seq=10,
            ts_ms=1_758_240_005_000,
            type=3,
            contents={"md5": "cd" * 16, "path": "msg\\attach\\aa\\2026-12\\Img\\bb"},
        )
        rig.fake.add_row(talker="confirm_room@chatroom", content="我方回复", seq=12, ts_ms=1_758_240_006_000, is_self=True)

        assert await rig.poller.poll(acct, only_sessions=["confirm_room@chatroom"]) == 1
        assert rig.poller.cursor_seq("wx01", "confirm_room@chatroom") == 12
        assert rig.poller.account_seq("wx01") == 3, "单会话快读不得污染全量轮询水位"

        # 下一轮全量轮询从 since_seq=3 拉回 seq=10 的群图片消息,且 seq=12 不重复发事件
        events_before = len(rig.store.list_events(event="message"))
        assert await rig.poller.poll(acct) == 1
        assert rig.poller.account_seq("wx01") == 12
        assert len(rig.store.list_events(event="message")) == events_before + 1
        saved = [m for m in rig.store.list_messages("wx01") if m["ext_msg_id"] == "quote_room@chatroom:10"]
        assert len(saved) == 1 and saved[0]["type"] == "image"
        assert len(json.loads(saved[0]["media_json"])) == 1
    finally:
        rig.store.close()


@pytest.mark.parametrize("large_chunked", [False, True])
async def test_capture_producer_prioritizes_pending_image_over_text_backlog_and_delivers_verified_quality(
    tmp_path, large_chunked
):
    """ITS-Relay 全链路:60 条文本积压后到达的待补图消息在缩略图阶段发 pending(thumb),高清/大原图就绪后下一 tick 立即优先补发。"""
    clock = [NOW]
    store = Store(str(tmp_path / "agent.db"), clock=lambda: int(clock[0] * 1000)).open()
    try:
        store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
        g = grant()
        adapter = Adapter(Binding(g.owner_user_id, UID, g.workbench_id, b"a" * 32, b"b" * 32, channel="wechat"))

        state = {"mode": "thumb"}
        large_orig = JPEG_ORIG + (b"\x00" * (2 * 1024 * 1024 + 4096))

        async def wa_media(path: str):
            if state["mode"] == "thumb":
                raise winagent_media_error(503, _error_bytes("wechat_media_thumbnail_only", retryable=True))
            if large_chunked:
                return large_orig, "original"
            return PNG_HD, "hd"

        app = object.__new__(AgentApp)
        app.store = store
        app.media = MediaStore(
            store,
            media_dir=str(tmp_path / "media"),
            downloader=UrllibDownloader(wa_media=wa_media),
            clock=lambda: int(clock[0] * 1000),
        )
        producer = WechatCaptureProducer(
            store=store,
            grant=g,
            adapter=adapter,
            root=tmp_path / "capture",
            media_provider=app._xunjia_institution_media,
            clock=lambda: clock[0],
        )
        ready(producer, adapter, g, clock)

        # 先灌入 45 条已就绪文本消息(超过单轮 _refresh LIMIT 20 的两页)
        text_msgs = [
            Message(
                "wx94", "wechat", Session("wx94", GROUP, "group", "报价群"), "in", "text",
                f"文本报价 {idx}", int(clock[0] * 1000) + idx, "chatlog", ext_msg_id=f"{GROUP}:{idx + 1}",
            )
            for idx in range(45)
        ]
        Events(store).ingest_batch(text_msgs, now_ms=int(clock[0] * 1000))
        for _ in range(4):
            clock[0] += 1
            producer.tick()

        # 图片到达,此时仅 _t.dat 缩略图在盘
        img_row = {
            "talker": GROUP,
            "seq": 100,
            "type": 3,
            "time": int(clock[0]),
            "isSelf": False,
            "content": "",
            "contents": {"md5": "ef" * 16, "path": "msg\\attach\\11\\2026-12\\Img\\22"},
        }
        img_msg = to_message("wx94", img_row, self_uid=UID)
        Events(store).ingest_batch([img_msg], now_ms=int(clock[0] * 1000))
        app.media.scan_messages()
        await app.media.fetch_eager()

        adapter.published.clear()
        clock[0] += 1
        producer.tick()
        first_facts = [p for p, _ in adapter.published if p["op"] == "capture_fact" and p["event"]["ext_msg_id"] == f"{GROUP}:100"]
        assert len(first_facts) == 1
        assert first_facts[0]["event"]["media_state"] == "pending"
        assert first_facts[0]["event"]["attachments"] == []
        assert first_facts[0]["event"]["media"][0]["quality"] == "thumb"
        assert first_facts[0]["event"]["media"][0]["state"] == "pending"

        # 30 秒后高清图或 >2MB 原图下载完成(仍在 60s 租约内) -> 单轮 tick 必须越过 45 条文本直接刷新并发完所有包
        state["mode"] = "clear"
        clock[0] += 31
        await app.media.fetch_eager()
        adapter.published.clear()
        producer.tick()

        media_updates = [p for p, _ in adapter.published if p["op"] == "capture_media"]
        assert len(media_updates) == 1
        ev = media_updates[0]["event"]
        assert media_updates[0]["media_revision"] == 1
        expected_quality = "original" if large_chunked else "hd"
        assert ev["attachments"][0]["quality"] == expected_quality
        assert ev["media"][0]["quality"] == expected_quality
        if large_chunked:
            assert ev["media_state"] == "chunked"
            chunks = [p for p, _ in adapter.published if p["op"] == "capture_media_chunk"]
            expected_chunks = (len(large_orig) + CHUNK_BYTES - 1) // CHUNK_BYTES
            assert len(chunks) == expected_chunks, "大原图分片应在单轮 16 包额度内完整发出"
        else:
            assert ev["media_state"] == "ready"
            assert base64.b64decode(ev["attachments"][0]["content_base64"]) == PNG_HD
    finally:
        store.close()


async def test_exhausted_thumbnail_retries_self_heal_via_explicit_backfill_without_moving_cursors(tmp_path):
    """恢复正例:自动重试 5 次耗尽停在 failed(thumbnail_only) 后,原图落盘并触发 backfill 能重置重拉并补发 capture_media。"""
    clock = [NOW]
    store = Store(str(tmp_path / "agent.db"), clock=lambda: int(clock[0] * 1000)).open()
    try:
        store.ensure_account("wx94", "wechat", state="running", self_uid=UID)
        store.cursor_set("wx94", CURSOR_PREFIX + GROUP, 50, native_account_uid=UID)
        g = grant()
        state = {"mode": "thumb"}

        async def wa_media(path: str):
            if state["mode"] == "thumb":
                raise winagent_media_error(503, _error_bytes("wechat_media_thumbnail_only", retryable=True))
            return JPEG_ORIG, "original"

        raw_row = {
            "talker": GROUP,
            "seq": 50,
            "type": 3,
            "time": int(clock[0]),
            "isSelf": False,
            "content": "",
            "contents": {"md5": "ab" * 16, "path": "msg\\attach\\33\\2026-12\\Img\\44"},
        }
        msg = to_message("wx94", raw_row, self_uid=UID)
        Events(store).ingest_batch([msg], now_ms=int(clock[0] * 1000))

        app = object.__new__(AgentApp)
        app.store = store
        app.events = Events(store)
        app.clock = lambda: int(clock[0] * 1000)
        app.cfg = SimpleNamespace(messages=SimpleNamespace(late_after_s=30))
        app.xunjia_v22_host = SimpleNamespace(capture=SimpleNamespace(authorized=lambda candidate: candidate == g))

        async def presence(_account):
            return {"state": "online", "self_uid": UID}

        async def native_read(**kwargs):
            assert kwargs == {"talker": GROUP, "since_seq": 49, "limit": 2}
            return [raw_row]

        app._xunjia_institution_presence = presence
        app.wechat_client = SimpleNamespace(read=native_read)
        app.media = MediaStore(
            store,
            media_dir=str(tmp_path / "media"),
            downloader=UrllibDownloader(wa_media=wa_media),
            clock=lambda: int(clock[0] * 1000),
        )

        [mid] = app.media.scan_messages()
        for _ in range(5):
            await app.media.fetch_eager()
            cur = app.media.get(mid)
            if cur["next_attempt_ms"] is not None:
                clock[0] = cur["next_attempt_ms"] / 1000.0
        exhausted = app.media.get(mid)
        assert exhausted["status"] == "failed" and exhausted["attempts"] == 5 and exhausted["next_attempt_ms"] is None

        # 耗尽后微信端用户点开图片落盘原图,执行定点 backfill 刷新
        cursors_before = [tuple(r) for r in store.con.execute("SELECT * FROM cursors")]
        state["mode"] = "original"
        repaired = await app._capture_wechat_media_refresh(g, GROUP, msg.ext_msg_id)
        assert repaired is True
        assert [tuple(r) for r in store.con.execute("SELECT * FROM cursors")] == cursors_before
        recovered = app.media.get(mid)
        assert recovered["status"] == "ready"
        assert json.loads(recovered["origin_json"])["quality"] == "original"
        assert app.media.read_file(mid) == JPEG_ORIG
    finally:
        store.close()


async def test_mail_ferry_labels_pending_pure_image_as_thumbnail_and_ready_as_hd_or_original(tmp_path):
    """邮件摆渡契约:纯图片未就绪 initial 件标『图片类型：缩略图』,高清就绪补发『图片类型：高清图』,纯文本省略该行。"""
    clock = Clock(start_ms=1_793_577_600_000)
    cfg = AgentConfig()
    cfg = replace(cfg, messages=replace(cfg.messages, capture_text=True))
    cfg.mail.enabled = True
    cfg.mail.inbound.host = "imap.synthetic.invalid"
    cfg.mail.inbound.user = "collector@synthetic.invalid"
    cfg.mail.inbound.enabled = False
    cfg.mail.outbound.host = "smtp.synthetic.invalid"
    cfg.mail.outbound.user = "collector@synthetic.invalid"
    cfg.mail.outbound.recipients = ["ibquote@synthetic.invalid"]
    cfg.mail.outbound.include_self = True
    native = FakeMainDb(str(tmp_path / "native.db"), self_uin="900001")
    wa, smtp = FakeWeChatWinAgent(), FakeSmtp()
    from qtrade_agent.media import FakeDownloader
    downloader = FakeDownloader()
    app = AgentApp(
        cfg,
        db_path=":memory:",
        data_dir=str(tmp_path),
        clock=clock,
        containers=FakeContainers(),
        adb=FakeAdb(),
        fs=FakeFs(),
        vault=FakeVault(),
        winagent_transport=wa,
        winagent_base_url="http://wa.synthetic.invalid",
        winagent_token=wa.token,
        qq_transport_factory=lambda acct: FakeOneBot(self_id=900001, clock=clock),
        maindb_factory=lambda uid, acct: LocalSqliteMainDb(native.path),
        smtp_factory=lambda route: smtp,
        imap_factory=lambda route: FakeImap(),
        pop3_factory=lambda route: FakePop3(),
        http=FakeHttp(),
        disk=FakeDisk(),
        downloader=downloader,
        boot_poll_s=0,
    ).open()
    try:
        app.store.ensure_account("wx01", "wechat", state="running", self_uid="wxid_mail")
        app.store.upsert_runtime("wx01", kind="wechat_pc")
        app.store.set_desired_state("wx01", "running")

        # 纯图片消息(无文本)刚到达、原图未下载
        wa.add_row(talker=GROUP, seq=1, content="", ts_ms=clock(), is_self=False, type=3, md5="aa" * 16)
        await app.wechat_poller.poll(WechatAccountView("wx01", "running", "wxid_mail"))
        await app.mail_outbound_tick()
        assert len(smtp.sent) == 1
        initial_mime = BytesParser(policy=policy.default).parsebytes(smtp.sent[0][2])
        initial_body = initial_mime.get_body(preferencelist=("plain",)).get_content()
        assert "图片类型：缩略图" in initial_body
        assert list(initial_mime.iter_attachments()) == []

        # 高清图下载就绪 -> 补发第二封『图片类型：高清图』并携带真实附件
        [mid] = app.media.scan_messages()
        row = app.media.get(mid)
        key = ref_key(json.loads(row["origin_json"]))
        downloader.blobs[key] = PNG_HD
        downloader.qualities[key] = "hd"
        await app.media.fetch_into(mid, now_ms=clock())
        await app.mail_outbound_tick()
        assert len(smtp.sent) == 2
        hd_mime = BytesParser(policy=policy.default).parsebytes(smtp.sent[1][2])
        hd_body = hd_mime.get_body(preferencelist=("plain",)).get_content()
        assert "图片类型：高清图" in hd_body
        assert [p.get_payload(decode=True) for p in hd_mime.iter_attachments()] == [PNG_HD]
    finally:
        app.store.close()


def test_pick_original_image_rejects_thumb_and_emoji_and_prefers_original_over_hd():
    """ossbox.images.pick_original_image 正反例:拒收 quality=thumb 与表情包,原图等级优先于高清图。"""
    assert pick_original_image([
        {"kind": "image", "quality": "thumb", "body": b"blurry-thumb", "size": 5000},
        {"type": 47, "kind": "表情包", "body": b"emoji-gif", "size": 90000},
    ]) is None

    hd_bigger = {"kind": "image", "quality": "hd", "body": b"h" * 4000, "size": 4000}
    orig_smaller = {"kind": "image", "quality": "original", "body": b"o" * 2000, "size": 2000}
    chosen = pick_original_image([hd_bigger, orig_smaller])
    assert chosen == orig_smaller
