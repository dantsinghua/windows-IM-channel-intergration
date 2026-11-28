"""P04 独立门：06 §2.1/2.4.1a/2.5、02 #62、2026-11-02 统一整改计划。

所有权归独立测试方；产品实现方不得改断言。断言独立来源于上述合同。
仅内存 Store、可拨时钟、FakeSMTP；不启动 MailService/Agent 或真实传输。
"""
from email import message_from_bytes
from email.header import decode_header, make_header

import pytest

from qtrade_agent.mail.backends import FakeSmtp, SmtpTemporaryError
from qtrade_agent.store import Store
from tests.test_mail_common import make_env


PARENT = "<command-20261102@sender.example>"
ANCESTORS = "<root-20261101@sender.example> <command-20261102@sender.example>"
CTX = {
    "account_id": "test-account", "channel": "qidian", "channel_cn": "企点",
    "session_id": "test-account:g_test", "session_name": "测试会话",
    "sender_kind": "group", "sender_name": "测试发件人", "sender_id": "test-peer",
    "ts": "2026-11-02T08:00:00+08:00", "msg_type": "text", "msg_type_cn": "文本",
    "summary": "isolated identity test", "text": "isolated identity test",
    "message_id": "message-identity", "template_version": "v1", "revoked": False,
}


class RecordingSmtp(FakeSmtp):
    """保留失败尝试的 wire 字节；只替换外部 SMTP 边界。"""

    def __init__(self):
        super().__init__()
        self.attempted = []

    def send(self, from_addr, to_addrs, msg_bytes):
        self.attempted.append(msg_bytes)
        return super().send(from_addr, to_addrs, msg_bytes)


@pytest.fixture
def rfc_env(clock, tmp_path):
    with_store = Store(":memory:", clock=clock).open()
    try:
        env = make_env(with_store, clock, tmp_path=tmp_path)
        env.smtp = RecordingSmtp()
        env.service.sender.smtp_factory = lambda route: env.smtp
        yield env
    finally:
        with_store.close()


def enqueue(env, kind):
    sender = env.service.sender
    if kind == "message":
        oid = sender.enqueue_message(dict(CTX), channel="qidian", account_id="test-account",
                                     ref_message_id="message-identity")
    elif kind == "receipt":
        iid = env.ms.inbox_insert(
            mailbox=env.mailbox, protocol="imap", folder="INBOX", uid=1, uidvalidity=1,
            rfc_message_id=PARENT, from_addr="ops@corp.example", subject="test command",
            received_ms=1_758_240_000_000, size_bytes=100, body_sha256="test-sha", status="DONE",
        )
        oid = sender.enqueue_receipt(
            route=env.service.routes.lookup(None, None), to_addr="ops@corp.example",
            ctx=dict(CTX, req_id="test-request", op="read_messages", result_code="DELIVERED"),
            values={"送达状态": "DELIVERED"}, inbox_id=iid, in_reply_to=PARENT,
        )
    else:
        assert kind == "alert"
        oid = sender.enqueue_alert(ctx=dict(CTX, code="MAIL_SMTP_FAILING"),
                                   lines=[("状态", "test only")], dedup_key="alert:identity")
    assert oid is not None, "隔离夹具必须成功入队，不能以环境错误代替 P04 RED"
    return oid


def assert_wire_identity(raw, expected):
    msg = message_from_bytes(raw)
    assert msg.get_all("Message-ID", []) == [expected], (
        "P04: wire 必须恰有一个 Message-ID，且等于既有持久 outbox RFC-ID"
    )
    return msg


@pytest.mark.parametrize("kind", ["message", "receipt", "alert"])
def test_each_kind_sends_exactly_one_persisted_message_id(rfc_env, kind):
    """捕获漏头、重复头及发送时另造 ID。"""
    env = rfc_env
    oid = enqueue(env, kind)
    before = env.ms.outbox_get(oid)
    assert before["rfc_message_id"].endswith("@qtrade.local>")
    assert env.service.sender.run_once().sent == 1
    assert env.ms.outbox_get(oid)["rfc_message_id"] == before["rfc_message_id"]
    assert_wire_identity(env.smtp.sent[0][2], before["rfc_message_id"])


@pytest.mark.parametrize("kind", ["message", "receipt", "alert"])
def test_repeated_render_uses_existing_id_without_mutating_ledger(rfc_env, kind):
    """捕获 build_mime 内生成 ID 或渲染回写账本。"""
    env = rfc_env
    oid = enqueue(env, kind)
    env.ms.outbox_update(oid, rfc_message_id="<persisted-fixed@qtrade.local>")
    before = env.ms.outbox_get(oid)
    route = env.service.routes.lookup(None, None)
    raws = [env.service.sender.build_mime(env.ms.outbox_get(oid), route) for _ in range(2)]
    assert env.ms.outbox_get(oid) == before
    for raw in raws:
        assert_wire_identity(raw, "<persisted-fixed@qtrade.local>")


@pytest.mark.parametrize("kind", ["message", "receipt", "alert"])
def test_automatic_retry_keeps_first_attempt_wire_identity(rfc_env, clock, kind):
    """捕获 451 后自动重试换 ID；首次失败 wire 也必须带头。"""
    env = rfc_env
    oid = enqueue(env, kind)
    expected = env.ms.outbox_get(oid)["rfc_message_id"]
    env.smtp.fail_times = 1
    env.smtp.fail_exc = SmtpTemporaryError("451 isolated temporary failure")
    assert env.service.sender.run_once().retried == 1
    retry = env.ms.outbox_get(oid)
    assert retry["status"] == "RETRY"
    assert retry["rfc_message_id"] == expected
    clock.set_ms(retry["next_attempt_ms"])
    assert env.service.sender.run_once().sent == 1
    assert len(env.outbox_rows()) == 1
    assert len(env.smtp.attempted) == 2
    for raw in env.smtp.attempted:
        assert_wire_identity(raw, expected)


@pytest.mark.parametrize("status", ["SENT", "DEAD", "DISCARDED"])
def test_terminal_resend_creates_new_identity_preserving_original_and_parent_chain(rfc_env, status):
    """02 #62：新行新 ID；原投递证据及回执父链不能被重发改写。"""
    env = rfc_env
    oid = enqueue(env, "receipt")
    env.ms.outbox_update(oid, status=status, references_hdr=ANCESTORS,
                         attempts=3, last_error="old evidence", smtp_response="old response")
    before = env.ms.outbox_get(oid)
    new_id = env.service.sender.resend(oid)
    new = env.ms.outbox_get(new_id)
    assert new_id != oid and len(env.outbox_rows()) == 2
    assert env.ms.outbox_get(oid) == before
    assert new["status"] == "QUEUED"
    assert new["dedup_key"] == before["dedup_key"] + "#2"
    assert new["rfc_message_id"] != before["rfc_message_id"]
    assert new["in_reply_to"] == PARENT and new["references_hdr"] == ANCESTORS
    assert env.service.sender.run_once().sent == 1
    msg = assert_wire_identity(env.smtp.sent[0][2], new["rfc_message_id"])
    assert msg.get_all("In-Reply-To") == [PARENT]
    assert msg.get_all("References") == [ANCESTORS]


@pytest.mark.parametrize("status", ["QUEUED", "RETRY", "SENDING"])
def test_nonterminal_resend_requeues_same_row_and_identity(rfc_env, status):
    """非终态重发清零排队，不复制新邮件或更换父链。"""
    env = rfc_env
    oid = enqueue(env, "receipt")
    env.ms.outbox_update(oid, status=status, references_hdr=ANCESTORS,
                         attempts=2, next_attempt_ms=9_999_999_999_999, last_error="temporary")
    before = env.ms.outbox_get(oid)
    assert env.service.sender.resend(oid) == oid
    row = env.ms.outbox_get(oid)
    assert len(env.outbox_rows()) == 1
    assert (row["status"], row["attempts"], row["next_attempt_ms"], row["last_error"]) == ("QUEUED", 0, 0, None)
    for key in ("rfc_message_id", "dedup_key", "in_reply_to", "references_hdr"):
        assert row[key] == before[key]
    assert env.service.sender.run_once().sent == 1
    assert_wire_identity(env.smtp.sent[0][2], before["rfc_message_id"])


def test_receipt_parent_headers_are_not_replaced_with_own_message_id(rfc_env):
    """保留既有正确父链，防 P04 修补覆盖 In-Reply-To/References。"""
    env = rfc_env
    oid = enqueue(env, "receipt")
    env.ms.outbox_update(oid, references_hdr=ANCESTORS)
    assert env.service.sender.run_once().sent == 1
    msg = message_from_bytes(env.smtp.sent[0][2])
    assert msg.get_all("In-Reply-To") == [PARENT]
    assert msg.get_all("References") == [ANCESTORS]


@pytest.mark.parametrize("field", ["rfc_message_id", "in_reply_to", "references_hdr", "subject"])
@pytest.mark.parametrize("separator", ["\r\n", "\r", "\n", "\t", "\v", "\f", "\u2028", "\u2029", "\x00"])
def test_identity_header_path_cannot_inject_an_extra_recipient(rfc_env, field, separator):
    """00 HDRSAN / 06 §2.4.1a：新加 ID 头也必须走原消毒边界。"""
    env = rfc_env
    oid = enqueue(env, "receipt")
    env.ms.outbox_update(oid, **{field: "<safe@qtrade.local>" + separator + "Bcc: attacker@example.invalid"})
    row = env.ms.outbox_get(oid)
    raw = env.service.sender.build_mime(row, env.service.routes.lookup(None, None))
    msg = message_from_bytes(raw)
    assert msg.get_all("Bcc", []) == []
    assert msg.get_all("To") == ["ops@corp.example"]
    assert len(msg.get_all("Message-ID", [])) == 1, "P04: 防注入不能以省略 Message-ID 实现"
    header = {"rfc_message_id": "Message-ID", "in_reply_to": "In-Reply-To",
              "references_hdr": "References", "subject": "Subject"}[field]
    value = str(make_header(decode_header(msg[header])))
    # Remove legal MIME folding only; user-supplied control bytes must be gone.
    unfolded = value.replace("\r\n ", " ").replace("\n ", " ")
    assert not any(c in unfolded for c in "\r\n\t\v\f\u2028\u2029\x00")


@pytest.mark.parametrize("size,want", [(199, 199), (200, 200), (201, 200)])
def test_subject_length_boundary_remains_sanitized(rfc_env, size, want):
    """P04 不得绕过现行 Subject <= 200 的统一设头入口。"""
    env = rfc_env
    oid = enqueue(env, "message")
    env.ms.outbox_update(oid, subject="s" * size)
    raw = env.service.sender.build_mime(env.ms.outbox_get(oid), env.service.routes.lookup(None, None))
    msg = message_from_bytes(raw)
    assert len(str(make_header(decode_header(msg["Subject"]))).replace("\n", "")) == want
