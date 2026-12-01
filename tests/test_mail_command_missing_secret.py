"""指令钥缺失 / 为空时拒绝，Vault 暂态不可达时保留原 UID 待验(F-02 / R6-125)。

规格:docs/06 §2.2 第 2 闸(签名不符 → ``SIG_INVALID``、不回执)、§2.3.4(``signature = HMAC-SHA256(key=secret, …)``,
密钥分发「只能吊销重生成」)、§2.7 ``MAIL_PARSE_FAILED``(白名单发件人的 ``SIG_INVALID``,subject ``inbox:<id>``)、
§5「签名不符 → 不执行、不回执、告警」、§6.1(指令签名钥只在 Vault、常量时间比较);02 #67/#68;
00 §11.1 [CRED]、§11.17 [MAILOPS]。

全部假件:``FakeVault``/``FakeImap``/``FakePop3``/``FakeSmtp``、内存库,只用合成假密钥。
本文件不锁修法(独立取钥函数的形状、#68 是否同步删路由登记、F-06 的事件循环取钥),只锁结果。
"""
from __future__ import annotations

import asyncio

import pytest
from starlette.testclient import TestClient

from qtrade_agent.adapters.wechat import FakeWeChatWinAgent
from qtrade_agent.app import AgentApp
from qtrade_agent.config import AgentConfig, RuntimeConfig
from qtrade_agent.mail.backends import FakeImap, FakePop3, FakeSmtp
from qtrade_agent.mail.codes import ACCEPTED, MAIL_PARSE_FAILED, RECEIVED, SIG_INVALID
from qtrade_agent.mail.config import MailHmacKey
from qtrade_agent.mail.fetcher import RawMail
from qtrade_agent.mail.service import MailService
from qtrade_agent.mail.sign import command_canonical, sign_header, verify
from qtrade_agent.maintenance import BackupConfig, FakeDisk
from qtrade_agent.models import CommandResult
from qtrade_agent.runtime import FakeAdb, FakeContainers
from qtrade_agent.runtime.runtime import FakeFs
from qtrade_agent.vault_client import FakeVault, VaultUnavailable
from qtrade_agent.webhook import FakeHttp
from tests.conftest import Clock
from tests.test_mail_common import OPS_ADDR, SHORT, build_catalog, command_mail, make_cfg

KEY_A = "synthetic-cmd-key-A-not-a-real-secret"
KEY_B = "synthetic-cmd-key-B-not-a-real-secret"
REF = "vault://mail/hmac/cmd/ops"
ADMIN = "t3-admin-token"


class FakeBus:
    def __init__(self):
        self.calls = []

    async def submit(self, cmd):
        self.calls.append(cmd)
        return CommandResult(ok=True, code="DELIVERED", trace_id="01J8T3TRACE", data={"message_id": "m"},
                             cost_ms=1, source="qidian_db")


def _feed(service: MailService, raw: bytes, uid: int) -> tuple[str, int]:
    mailbox = next(iter(service.fetchers))
    status = service.ingest.ingest_raw(RawMail(mailbox=mailbox, protocol="imap", folder="INBOX",
                                               size_bytes=len(raw), raw=raw, uid=uid, uidvalidity=1))
    return status, int(service.ms.inbox_list(limit=1)[0]["id"])


def _forged(n: int, *, secret: str = "") -> bytes:
    """白名单 From + 用 ``secret`` 正确算出的签名;``secret=""`` 即攻击者自己能算的空密钥签名。"""
    return command_mail(req_id=f"t3-{n:04d}", nonce=f"t3nonce{n:04d}", message_id=f"<t3-{n}@corp.example>",
                        secret=secret)


def _row(service: MailService, inbox_id: int) -> dict:
    return dict(service.ms.inbox_get(inbox_id))


def _receipts(service: MailService) -> list[dict]:
    return [dict(r) for r in service.ms.con.execute("SELECT * FROM mail_outbox WHERE kind='receipt'")]


def _bus_calls_after_dispatch(service: MailService) -> int:
    bus = FakeBus()
    asyncio.run(service.dispatch(bus))
    return len(bus.calls)


def _assert_rejected_as_sig_invalid(service: MailService, alerts, status: str, inbox_id: int) -> None:
    assert status == SIG_INVALID
    row = _row(service, inbox_id)
    assert row["status"] == SIG_INVALID and row["sig_ok"] == 0
    assert _receipts(service) == []                                      # §2.2 / §5:不回执
    assert alerts.is_firing(MAIL_PARSE_FAILED, f"inbox:{inbox_id}")      # §2.7 / §5:告警
    assert _bus_calls_after_dispatch(service) == 0                       # 不进总线


def _assert_fetch_deferred(service: MailService, raw: bytes) -> tuple[str, int]:
    fetcher = next(iter(service.fetchers.values()))
    imap = fetcher.imap_factory()
    uid = imap.add(raw)
    before = service.ms.imap_watermark(fetcher.owner, "INBOX")[1]
    service.fetch_once()
    assert service.ms.imap_watermark(fetcher.owner, "INBOX")[1] == before < uid
    row = service.ms.inbox_by_uid(fetcher.mailbox, "INBOX", imap.uidvalidity, uid)
    assert row is None or (row["status"] == RECEIVED and row["sig_ok"] != 1)
    assert _receipts(service) == []
    assert _bus_calls_after_dispatch(service) == 0
    return fetcher.owner, uid


# ══════════════════════════════════════════════════ ① sign.verify:空密钥 / 无密钥不得通过
def _canonical() -> str:
    return command_canonical(req_id="t3-0001", account_id="qd01", op="send_text", session="qd01:415011447",
                             args={"text": "x", "session": "qd01:415011447"},
                             timestamp="2025-09-19T08:00:00+08:00", nonce="t3nonce0001")


def test_verify_rejects_signature_computed_with_empty_secret():
    c = _canonical()
    assert verify(c, "", sign_header(c, "")) is False
    assert verify(c, "", sign_header(c, "")[len("hmac-sha256="):].upper()) is False


def test_verify_with_absent_secret_never_passes():
    c = _canonical()
    try:
        ok = verify(c, None, sign_header(c, ""))                          # type: ignore[arg-type]
    except Exception:                                                     # noqa: BLE001 —— 抛错也算「没通过」
        ok = False
    assert ok is not True


def test_verify_still_accepts_correct_key_and_rejects_wrong_key():
    c = _canonical()
    good = sign_header(c, KEY_A)
    assert verify(c, KEY_A, good) is True
    assert verify(c, KEY_A, good[len("hmac-sha256="):].upper()) is True   # §6.1:允许无前缀、大小写混写
    assert verify(c, KEY_A, sign_header(c, KEY_B)) is False
    assert verify(c, KEY_A, "") is False


# ══════════════════════════════════════════════════ ①② MailService:取钥结果为空 / 缺失
def _service(store, clock, *, secret_of=..., hmac=None) -> MailService:
    cfg = make_cfg(archive_dir="/tmp/qtrade-t3-unused-archive")
    if hmac is not None:
        cfg.inbound.hmac = hmac
    kw = {} if secret_of is ... else {"secret_of": secret_of}
    imap, pop3, smtp = FakeImap(), FakePop3(), FakeSmtp()
    return MailService(store, cfg, catalog=build_catalog(), clock=clock, alerts=_alerts(store, clock),
                       imap_factory=lambda r: imap, pop3_factory=lambda r: pop3, smtp_factory=lambda r: smtp, **kw)


def _alerts(store, clock):
    from qtrade_agent.alerts import Alerts
    from qtrade_agent.events import Events
    return Alerts(Events(store), clock=clock)


def test_default_secret_provider_does_not_let_empty_key_signature_through(store, clock):
    svc = _service(store, clock)                                          # 不注入取钥函数
    status, iid = _feed(svc, _forged(1), uid=1)
    _assert_rejected_as_sig_invalid(svc, svc.alerts, status, iid)


def test_secret_provider_returning_empty_string_rejects_empty_key_signature(store, clock):
    svc = _service(store, clock, secret_of=lambda ref: "")
    status, iid = _feed(svc, _forged(1), uid=1)
    _assert_rejected_as_sig_invalid(svc, svc.alerts, status, iid)


def test_secret_provider_returning_none_is_sig_invalid(store, clock):
    svc = _service(store, clock, secret_of=lambda ref: None)
    status, iid = _feed(svc, _forged(1), uid=1)
    _assert_rejected_as_sig_invalid(svc, svc.alerts, status, iid)


def test_secret_provider_raising_fails_closed(store, clock):
    refs = []

    def unavailable(ref):
        refs.append(ref)
        raise VaultUnavailable("winagent_offline")

    svc = _service(store, clock, secret_of=unavailable)
    _assert_fetch_deferred(svc, _forged(1, secret=KEY_A))
    assert refs == [REF]


def test_sender_without_registered_key_stays_sig_invalid_without_receipt(store, clock):
    svc = _service(store, clock, secret_of=lambda ref: KEY_A, hmac={})
    status, iid = _feed(svc, _forged(1, secret=KEY_A), uid=1)
    assert status == SIG_INVALID and _row(svc, iid)["sig_ok"] == 0
    assert _receipts(svc) == []
    assert _bus_calls_after_dispatch(svc) == 0


# ══════════════════════════════════════════════════ ②③④⑤ 生产装配:AgentApp 自己的取钥 + FakeVault + #67/#68
class Rig:
    def __init__(self, agent: AgentApp, client: TestClient):
        self.agent, self.client = agent, client

    @property
    def mail(self) -> MailService:
        return self.agent.mail

    @property
    def vault(self) -> FakeVault:
        return self.agent.vault

    def h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {ADMIN}"}

    def issue(self, short: str = SHORT) -> str:
        r = self.client.post("/api/v1/mail/hmac-keys", headers=self.h(), json={"sender": OPS_ADDR, "short_name": short})
        assert r.status_code == 200
        return r.json()["secret"]

    def revoke(self, short: str = SHORT) -> None:
        assert self.client.delete(f"/api/v1/mail/hmac-keys/{short}", headers=self.h()).status_code == 200


def _make_rig(tmp_path, *, secret_ref: str = REF) -> Rig:
    clock = Clock(auto_step_ms=50)
    mail_cfg = make_cfg(archive_dir=str(tmp_path / "mail-archive"))
    mail_cfg.inbound.hmac = {SHORT: MailHmacKey(short_name=SHORT, from_addr=OPS_ADDR, secret_ref=secret_ref)}
    cfg = AgentConfig(backup=BackupConfig(backup_dir=str(tmp_path / "backup")),
                      runtime=RuntimeConfig(accounts_dir=str(tmp_path / "accounts")), mail=mail_cfg)
    imap, pop3, smtp = FakeImap(), FakePop3(), FakeSmtp()
    wechat = FakeWeChatWinAgent()
    agent = AgentApp(cfg, db_path=str(tmp_path / "agent.db"), clock=clock,
                     containers=FakeContainers(), adb=FakeAdb(), vault=FakeVault(),
                     winagent_transport=wechat, winagent_base_url="http://winagent.fake:17610",
                     winagent_token=wechat.token, fs=FakeFs(), wsl_total_mb=11264, boot_poll_s=0,
                     http=FakeHttp(), disk=FakeDisk(free=100_000), data_dir=str(tmp_path),
                     imap_factory=lambda r: imap, pop3_factory=lambda r: pop3, smtp_factory=lambda r: smtp).open()
    agent.store.ensure_account("qd01", "qidian", state="running", self_uid="3007373675")
    agent.store.upsert_api_client(app_id="console", name="控制台", level="admin", token=ADMIN)
    client = TestClient(agent.create_api(), client=("127.0.0.1", 40000))
    client.__enter__()
    return Rig(agent, client)


@pytest.fixture
def rig(tmp_path):
    r = _make_rig(tmp_path)
    yield r
    r.client.__exit__(None, None, None)
    r.agent.store.close()


@pytest.fixture
def rig_empty_ref(tmp_path):
    r = _make_rig(tmp_path, secret_ref="")
    yield r
    r.client.__exit__(None, None, None)
    r.agent.store.close()


def _put_key(rig: Rig, value: str) -> None:
    asyncio.run(rig.vault.put("mail/hmac/cmd/ops", value, scope="mail"))


# ── ② 已登记发件人、Vault 里没有这把钥
def test_registered_sender_key_missing_in_vault_rejects_empty_key_signature(rig):
    assert not rig.vault.offline
    assert "mail/hmac/cmd/ops" not in rig.vault.entries
    status, iid = _feed(rig.mail, _forged(1), uid=1)
    _assert_rejected_as_sig_invalid(rig.mail, rig.agent.alerts, status, iid)


def test_registered_sender_key_missing_in_vault_rejects_arbitrary_key_signature(rig):
    status, iid = _feed(rig.mail, _forged(1, secret=KEY_B), uid=1)
    _assert_rejected_as_sig_invalid(rig.mail, rig.agent.alerts, status, iid)


def test_vault_entry_with_empty_value_rejects_empty_key_signature(rig):
    _put_key(rig, "")
    status, iid = _feed(rig.mail, _forged(1), uid=1)
    _assert_rejected_as_sig_invalid(rig.mail, rig.agent.alerts, status, iid)


def test_registration_with_empty_secret_ref_rejects_empty_key_signature(rig_empty_ref):
    status, iid = _feed(rig_empty_ref.mail, _forged(1), uid=1)
    _assert_rejected_as_sig_invalid(rig_empty_ref.mail, rig_empty_ref.agent.alerts, status, iid)


# ── ③ #68 吊销之后
def test_after_revoke_forged_empty_key_command_is_rejected_end_to_end(rig):
    rig.issue()
    rig.revoke()
    status, iid = _feed(rig.mail, _forged(1), uid=1)
    _assert_rejected_as_sig_invalid(rig.mail, rig.agent.alerts, status, iid)


def test_after_revoke_old_key_command_is_rejected(rig):
    old = rig.issue()
    rig.revoke()
    status, iid = _feed(rig.mail, _forged(1, secret=old), uid=1)
    assert status == SIG_INVALID and _row(rig.mail, iid)["sig_ok"] == 0
    assert _receipts(rig.mail) == []


def test_reissue_same_short_name_after_revoke_restores_acceptance(rig):
    """06 §2.3.4「只能吊销重生成」:重生成的新钥可用,旧钥不可用。"""
    old = rig.issue()
    rig.revoke()
    new = rig.issue()
    status, iid = _feed(rig.mail, _forged(1, secret=new), uid=1)
    assert status == ACCEPTED and _row(rig.mail, iid)["sig_ok"] == 1
    status, iid = _feed(rig.mail, _forged(2, secret=old), uid=2)
    assert status == SIG_INVALID


# ── ④ 正向保护:钥存在时旧行为不变
def test_issued_key_signs_commands_that_are_accepted(rig):
    secret = rig.issue()
    status, iid = _feed(rig.mail, _forged(1, secret=secret), uid=1)
    assert status == ACCEPTED and _row(rig.mail, iid)["sig_ok"] == 1


def test_key_present_correct_signature_accepted_wrong_signature_sig_invalid(rig):
    _put_key(rig, KEY_A)
    status, iid = _feed(rig.mail, _forged(1, secret=KEY_A), uid=1)
    assert status == ACCEPTED and _row(rig.mail, iid)["sig_ok"] == 1
    status, iid = _feed(rig.mail, _forged(2, secret=KEY_B), uid=2)
    assert status == SIG_INVALID and _row(rig.mail, iid)["sig_ok"] == 0
    assert rig.agent.alerts.is_firing(MAIL_PARSE_FAILED, f"inbox:{iid}")
    assert _receipts(rig.mail) == []


# ── ⑤ Vault 暂态不可达:水位不推进，恢复后按原签名判定
def test_vault_unavailable_fails_closed_for_empty_key_signature(rig):
    _put_key(rig, KEY_A)
    rig.vault.offline = True
    owner, uid = _assert_fetch_deferred(rig.mail, _forged(1))

    rig.vault.offline = False
    rig.mail.fetch_once()
    assert rig.mail.ms.imap_watermark(owner, "INBOX")[1] == uid
    row = rig.mail.ms.inbox_by_message_id("<t3-1@corp.example>")
    assert row is not None
    _assert_rejected_as_sig_invalid(rig.mail, rig.agent.alerts, row["status"], row["id"])
