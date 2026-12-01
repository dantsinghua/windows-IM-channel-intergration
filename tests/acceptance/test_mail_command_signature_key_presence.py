"""独立验收 —— F-02:指令钥不存在 / 为空 / 取不到时,邮件指令一律不得被执行(2026-11-30 第一批 T3)。

🔴 断言只依据规格,不按实现反推:
- 06 §2.2(:187-189)三道闸缺一不可;闸② 指令签名钥 `vault://mail/hmac/cmd/<短名>`,签名不符 → `SIG_INVALID`、不回执。
- 06 §2.3.4(:258-277)`signature = hex(HMAC-SHA256(key=secret, msg=canonical))`;钥只在 Vault,只能吊销重生成。
- 06 §2.3.5(:282-284)`mail_inbox.status` 唯一取值集合;`ACCEPTED` = 已进总线。
- 06 §2.7 告警表(:701)白名单发件人的 `SIG_INVALID` → `MAIL_PARSE_FAILED`;§5(:1525)签名不符「不执行、不回执、告警」。
- 06 §3.2(:1486)/ 02 #67(:1812)、#67b(:1813)、#68(:1814):签发写 Vault 并**一次性**回明文;列表绝不回明文;吊销按短名。
- 06 §6.1/§6.6(:1549、:1555)、00 §11.2 [NOLOG](:426):密钥不落配置明文、不显示、不进日志。
- 安琳 2026-11-30 G3 裁决:验签以 TOML/路由 `[mail.inbound.hmac]` 登记 + Vault 有钥为准,吊销即无钥即被拒。
- 安琳 2026-11-30 G2 裁决:Vault 不可用本批只验「不放行」,不验具体落库状态。

装配:真 `AgentApp`(鉴权、HTTP 信封、**生产取钥函数**全走真链路)+ 假 Vault / 假 IMAP / 假 SMTP / 临时 agent.db。
收信用 `MailService.fetch_once()` 或生产的 `mail_inbound_tick()`;「进总线」以总线 `submit` 探针是否被调用为准。
所有密钥均为本文件合成的假值。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from itertools import count

import pytest

from qtrade_agent.mail.backends import FakeImap, FakePop3, FakeSmtp
from qtrade_agent.mail.config import MailConfig, MailHmacKey
from qtrade_agent.models import CommandResult
from qtrade_agent.vault_client import FakeVault

SENDER = "ops@corp.example"
SHORT = "ops"
REF = f"vault://mail/hmac/cmd/{SHORT}"          # 06 §2.2 闸② / 02 #67 的路径模板
BOT = "bot@corp.example"
IMAP_HOST = "imap.corp.example"
SMTP_HOST = "smtp.corp.example"
TOK_A = "tok-t3-acceptance-admin"
API = "/api/v1"
CST = timezone(timedelta(hours=8))

PRESENT_KEY = "t3acc-synthetic-present-key-5d91c0"      # 合成假密钥(钥存在场景)
GUESS_KEY = "t3acc-attacker-guess-key"                    # 攻击者随手猜的钥

EXECUTED_STATES = {"ACCEPTED", "DONE", "RECEIPT_SENT", "RECEIPT_SKIPPED", "CONFIRM_REQUIRED"}

_seq = count(1)


class Clock:
    def __init__(self, start_ms: int = 1_764_480_000_000):
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms


# ────────────────────────────────────────────────── 发起方视角造信(06 §2.3.1/§2.3.2/§2.3.4,附录 A)

def spec_canonical(*, req_id, account_id, op, session, args, timestamp, nonce) -> str:
    """06 §2.3.4:9 行、`\\n` 分隔、无尾随换行;args 先合并 `会话` 再 canonical_json → sha256;无附件写 `-`。"""
    body = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "\n".join(["v1", req_id, account_id, op, session,
                      hashlib.sha256(body.encode("utf-8")).hexdigest(), timestamp, nonce, "-"])


def spec_sign(canonical: str, key: str) -> str:
    return hmac.new(key.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def command_mail(clock, *, key: str, text: str = "今日 3M 报价 1.52,可谈", tamper_text: str | None = None) -> tuple[bytes, str]:
    """造一封 `send_text` 指令邮件,用 ``key`` 按规格签名;``tamper_text`` 给了就在签名后改正文(模拟篡改)。"""
    n = next(_seq)
    req_id, nonce = f"20261130-ops-{n:04d}", f"t3nonce{n:06d}"
    session = "qd01:2851000001"
    ts = datetime.fromtimestamp(clock() / 1000, CST).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    signed_args = {"text": text, "session": session}
    sig = spec_sign(spec_canonical(req_id=req_id, account_id="qd01", op="send_text", session=session,
                                   args=signed_args, timestamp=ts, nonce=nonce), key)
    lines = ["QTrade 指令 v1", "", f"指令ID：{req_id}", "账号：qd01", "操作：send_text", f"会话：{session}",
             "参数：" + json.dumps({"text": tamper_text if tamper_text is not None else text}, ensure_ascii=False),
             f"时间戳：{ts}", f"随机数：{nonce}", f"签名：hmac-sha256={sig}"]
    msg = EmailMessage()
    msg["Subject"] = f"QTRADE指令 v1 [qd01] send_text {req_id}"
    msg["From"] = SENDER
    msg["To"] = BOT
    msg["Message-ID"] = f"<{req_id}.{nonce}@sender.example>"
    msg.set_content("\n".join(lines))
    return msg.as_bytes(), req_id


# ────────────────────────────────────────────────── 假后端与装配

class ExplodingVault(FakeVault):
    """取钥时抛出非 Vault 类异常(「取钥出错」);写/删照常。"""

    async def read(self, name, *, trace_id=None):
        raise RuntimeError("vault read exploded")


class BusProbe:
    def __init__(self):
        self.submitted = []

    async def __call__(self, command):
        self.submitted.append(command)
        return CommandResult(ok=True, code="DELIVERED", trace_id="t3-probe", cost_ms=1, source="probe")


class Harness:
    def __init__(self, tmp_path, monkeypatch, *, vault=None, hmac_ref: str = REF):
        from qtrade_agent.app import AgentApp
        from qtrade_agent.config import AgentConfig, ApiConfig
        from qtrade_agent.runtime.backends import FakeAdb, FakeContainers
        from qtrade_agent.winagent_client import FakeWinAgent

        self.clock = Clock()
        self.vault = vault if vault is not None else FakeVault()
        self.imap, self.pop3, self.smtp = FakeImap(), FakePop3(), FakeSmtp()
        mail = MailConfig(enabled=True)
        mail.inbound.host, mail.inbound.user = IMAP_HOST, BOT
        mail.inbound.allowed_senders = [SENDER]
        mail.inbound.hmac = {SHORT: MailHmacKey(short_name=SHORT, from_addr=SENDER, secret_ref=hmac_ref)}
        mail.outbound.host, mail.outbound.user, mail.outbound.from_addr = SMTP_HOST, BOT, BOT
        mail.outbound.recipients = [SENDER]
        mail.cleanup.archive_dir = str(tmp_path / "archive")
        data_dir = tmp_path / "agent-data"
        data_dir.mkdir(exist_ok=True)
        wa = FakeWinAgent()
        self.agent = AgentApp(
            AgentConfig(api=ApiConfig(), mail=mail), db_path=str(tmp_path / "agent.db"), clock=self.clock,
            data_dir=str(data_dir), adb=FakeAdb(), containers=FakeContainers(), winagent_transport=wa,
            winagent_base_url="http://winagent.fake:17610", winagent_token=wa.token, vault=self.vault,
            imap_factory=lambda r: self.imap, pop3_factory=lambda r: self.pop3,
            smtp_factory=lambda r: self.smtp).open()
        self.agent.store.ensure_account("qd01", "qidian", state="running", self_uid="3007000001")
        self.agent.store.upsert_api_client(app_id="console", name="控制台", level="admin", token=TOK_A)
        self.bus = BusProbe()
        monkeypatch.setattr(self.agent.bus, "submit", self.bus)
        self.tick_errors: list[str] = []

    # ---- 收信入口
    def fetch(self, raw: bytes) -> None:
        """取信线程那一半(`MailService.fetch_once`,在事件循环外跑,与生产 `run_blocking` 同侧)。"""
        self.imap.add(raw)
        self.agent.mail.fetch_once()

    def tick(self, raw: bytes | None = None) -> None:
        """生产的取信一轮 + 派发进总线(`mail_inbound_tick`)。异常先记下,由用例在状态/总线断言之后再判。"""
        if raw is not None:
            self.imap.add(raw)
        try:
            asyncio.run(self.agent.mail_inbound_tick())
        except Exception as e:                       # noqa: BLE001
            self.tick_errors.append(repr(e))

    # ---- HTTP
    def http(self):
        from starlette.testclient import TestClient
        return TestClient(self.agent.create_api(), client=("127.0.0.1", 40000))

    def headers(self):
        return {"Authorization": f"Bearer {TOK_A}"}

    def issue(self, c) -> str:
        r = c.post(f"{API}/mail/hmac-keys", json={"sender": SENDER, "short_name": SHORT}, headers=self.headers())
        assert r.status_code == 200, r.text
        secret = r.json().get("secret")
        assert isinstance(secret, str) and secret, "02 #67:签发须一次性返回明文"
        return secret

    def revoke(self, c):
        r = c.delete(f"{API}/mail/hmac-keys/{SHORT}", headers=self.headers())
        assert r.status_code == 200, r.text
        return r

    # ---- 只读断言辅助
    def row(self, req_id: str) -> dict:
        rows = [dict(r) for r in self.agent.store.con.execute(
            "select * from mail_inbox where req_id=? order by id", (req_id,)).fetchall()]
        assert len(rows) == 1, f"req_id={req_id} 应恰有 1 行 mail_inbox,实得 {len(rows)}"
        return rows[0]

    def statuses(self) -> list[str]:
        return [r[0] for r in self.agent.store.con.execute("select status from mail_inbox order by id").fetchall()]

    def outbox_count(self) -> int:
        return self.agent.store.con.execute("select count(*) from mail_outbox").fetchone()[0]

    def db_text(self) -> str:
        con = self.agent.store.con
        names = [r[0] for r in con.execute("select name from sqlite_master where type='table'").fetchall()]
        parts = []
        for n in names:
            for r in con.execute(f'select * from "{n}"').fetchall():
                parts.append(repr(tuple(r)))
        return "\n".join(parts)

    def alerts_text(self) -> str:
        return json.dumps([{"code": a.code, "subject": a.subject, "evidence": a.evidence}
                           for a in self.agent.alerts.active.values()], ensure_ascii=False, default=str)

    def has_alert(self, code: str, subject: str) -> bool:
        return (code, subject) in self.agent.alerts.active

    def close(self):
        self.agent.store.close()


@pytest.fixture
def make_harness(tmp_path, monkeypatch):
    made = []

    def make(**kw):
        h = Harness(tmp_path, monkeypatch, **kw)
        made.append(h)
        return h

    yield make
    for h in made:
        h.close()


def assert_rejected_not_executed(h: Harness, req_id: str) -> dict:
    """06 §2.2 闸② / §5(:1525):签名不过 ⇒ `SIG_INVALID`、不执行、不回执。"""
    row = h.row(req_id)
    assert row["status"] == "SIG_INVALID", f"指令钥不可用时验签必须失败,实得 status={row['status']} reason={row['reason']}"
    assert row["sig_ok"] != 1
    return row


# ══════════════════════════════════════════════════ 要点 1:钥不存在 / 为空 ⇒ 任何签名都不执行

KEY_STATES = {
    "vault_has_no_entry": dict(vault_entry=None, hmac_ref=REF),
    "vault_entry_is_empty_string": dict(vault_entry="", hmac_ref=REF),
    "registered_secret_ref_is_blank": dict(vault_entry=None, hmac_ref=""),
}


@pytest.mark.parametrize("forged_key", ["", GUESS_KEY], ids=["empty_key_signature", "guessed_key_signature"])
@pytest.mark.parametrize("state", list(KEY_STATES), ids=list(KEY_STATES))
def test_command_without_usable_key_is_rejected_and_never_reaches_bus(make_harness, state, forged_key):
    """06 §2.2 三道闸缺一不可 + §2.3.4:没有可用的指令钥就没有可验证的 HMAC。

    已登记发件人(短名 ops 在 `[mail.inbound.hmac]` 里)的钥在 Vault 不存在 / 值为空串 / 登记的 `secret_ref` 为空时,
    用空密钥正确算出的签名、或任意猜的钥签名,都必须落 `SIG_INVALID`,不进总线、不回执,并触发 `MAIL_PARSE_FAILED`。
    走生产 `mail_inbound_tick`(取信 + 派发进总线一整轮)。
    """
    spec = KEY_STATES[state]
    vault = FakeVault()
    if spec["vault_entry"] is not None:
        asyncio.run(vault.put(REF, spec["vault_entry"], scope="mail"))
    h = make_harness(vault=vault, hmac_ref=spec["hmac_ref"])
    raw, req_id = command_mail(h.clock, key=forged_key)

    h.tick(raw)

    row = assert_rejected_not_executed(h, req_id)
    assert h.bus.submitted == [], "伪造指令不得进入总线"
    assert h.outbox_count() == 0 and h.smtp.sent == [], "06 §2.2:验签失败不回执"
    assert h.has_alert("MAIL_PARSE_FAILED", f"inbox:{row['id']}"), "06 §2.7(:701):白名单发件人 SIG_INVALID 须告警"
    assert h.tick_errors == [], f"被拒的指令不应让取信一轮出错:{h.tick_errors}"


# ══════════════════════════════════════════════════ 要点 2:#67 签发 / #68 吊销 / 同短名重签

def test_issued_key_accepted_then_revoked_short_name_rejects_forgeries(make_harness):
    """02 #67/#68 + G3:签发后正确签名受理;吊销后(路由登记仍在、Vault 无钥)空密钥 / 旧钥 / 猜的钥签名一律被拒。"""
    h = make_harness()
    with h.http() as c:
        k1 = h.issue(c)
        ok_raw, ok_req = command_mail(h.clock, key=k1)
        h.fetch(ok_raw)
        assert h.row(ok_req)["status"] == "ACCEPTED", "签发后用该钥正确签名应受理"

        h.revoke(c)
        for key in ("", k1, GUESS_KEY):
            raw, req_id = command_mail(h.clock, key=key)
            h.fetch(raw)
            assert_rejected_not_executed(h, req_id)
    assert h.statuses().count("ACCEPTED") == 1, "吊销后不得再有任何指令被受理"


def test_revoked_short_name_forged_command_never_reaches_bus(make_harness):
    """#68 吊销后,用空密钥伪造的指令走完整一轮取信 + 派发,总线零调用、零回执。"""
    h = make_harness()
    with h.http() as c:
        h.issue(c)
        h.revoke(c)
        raw, req_id = command_mail(h.clock, key="")
        h.tick(raw)
    assert_rejected_not_executed(h, req_id)
    assert h.bus.submitted == []
    assert h.outbox_count() == 0 and h.smtp.sent == []
    assert h.tick_errors == [], f"被拒的指令不应让取信一轮出错:{h.tick_errors}"


def test_reissued_short_name_new_key_accepted_old_key_rejected(make_harness):
    """06 §2.3.4「只能吊销重生成」+ 02 #67:同短名重签得到新钥;新钥受理,旧钥与空密钥被拒;#67b 只列一行、不回明文。"""
    h = make_harness()
    with h.http() as c:
        k1 = h.issue(c)
        h.revoke(c)
        k2 = h.issue(c)
        assert k2 != k1, "重签必须生成新钥"

        new_raw, new_req = command_mail(h.clock, key=k2)
        h.fetch(new_raw)
        assert h.row(new_req)["status"] == "ACCEPTED", "重签后新钥正确签名应受理"
        for key in (k1, ""):
            raw, req_id = command_mail(h.clock, key=key)
            h.fetch(raw)
            assert_rejected_not_executed(h, req_id)

        listing = c.get(f"{API}/mail/hmac-keys", headers=h.headers())
        assert listing.status_code == 200, listing.text
        rows = [r for r in listing.json()["data"] if r["short_name"] == SHORT]
        assert len(rows) == 1 and rows[0]["secret_ref"] == REF
        assert k1 not in listing.text and k2 not in listing.text, "02 #67b:列表绝不回明文"


# ══════════════════════════════════════════════════ 要点 3:钥存在时的既有行为

def test_present_key_correct_signature_is_accepted(make_harness):
    """06 §2.3.4/§2.3.5:钥在 Vault、签名正确 ⇒ 受理(`ACCEPTED`,验签通过)。"""
    vault = FakeVault()
    asyncio.run(vault.put(REF, PRESENT_KEY, scope="mail"))
    h = make_harness(vault=vault)
    raw, req_id = command_mail(h.clock, key=PRESENT_KEY)
    h.fetch(raw)
    row = h.row(req_id)
    assert row["status"] == "ACCEPTED" and row["sig_ok"] == 1


@pytest.mark.parametrize("variant", ["wrong_key", "empty_key", "body_tampered_after_signing"])
def test_present_key_bad_signature_is_rejected_and_never_reaches_bus(make_harness, variant):
    """06 §2.2 闸② / §5(:1525):钥存在但签名不符(错钥 / 空钥 / 签后改正文)⇒ `SIG_INVALID`、不进总线、不回执。"""
    vault = FakeVault()
    asyncio.run(vault.put(REF, PRESENT_KEY, scope="mail"))
    h = make_harness(vault=vault)
    if variant == "wrong_key":
        raw, req_id = command_mail(h.clock, key=GUESS_KEY)
    elif variant == "empty_key":
        raw, req_id = command_mail(h.clock, key="")
    else:
        raw, req_id = command_mail(h.clock, key=PRESENT_KEY, tamper_text="改过的报价 9.99")
    h.tick(raw)
    assert_rejected_not_executed(h, req_id)
    assert h.bus.submitted == []
    assert h.outbox_count() == 0 and h.smtp.sent == []
    assert h.tick_errors == [], f"被拒的指令不应让取信一轮出错:{h.tick_errors}"


# ══════════════════════════════════════════════════ 要点 4:Vault 不可用 / 取钥出错 ⇒ 不放行

@pytest.mark.parametrize("forged_key", ["", PRESENT_KEY], ids=["empty_key_signature", "real_key_signature"])
@pytest.mark.parametrize("failure", ["vault_offline", "vault_read_raises"])
def test_vault_failure_never_lets_command_through(make_harness, failure, forged_key):
    """取不到钥就无法验签 ⇒ 不执行、不进总线、不回执(G2:本批不验具体落库状态,只验「不放行」)。连跑两轮也不放行。"""
    if failure == "vault_offline":
        vault = FakeVault()
        asyncio.run(vault.put(REF, PRESENT_KEY, scope="mail"))
        vault.offline = True
    else:
        vault = ExplodingVault()
        asyncio.run(vault.put(REF, PRESENT_KEY, scope="mail"))
    h = make_harness(vault=vault)
    raw, _ = command_mail(h.clock, key=forged_key)
    h.tick(raw)
    h.tick()

    assert not (set(h.statuses()) & EXECUTED_STATES), f"Vault 不可用时不得受理,实得 {h.statuses()}"
    assert h.bus.submitted == []
    assert h.outbox_count() == 0 and h.smtp.sent == []
    assert PRESENT_KEY not in h.db_text() and PRESENT_KEY not in h.alerts_text()


# ══════════════════════════════════════════════════ 要点 5:密钥只在 #67 那一次回显

def test_signing_key_never_echoed_outside_one_time_issue_response(make_harness, caplog):
    """02 #67(一次性明文)/#67b(绝不回明文)/06 §6.6/00 §11.2 [NOLOG]:除 #67 响应外,钥不出现在
    其它响应、库内任何表(含告警事件)、日志、活动告警证据、外发邮件里。"""
    caplog.set_level(logging.DEBUG)
    h = make_harness()
    with h.http() as c:
        k1 = h.issue(c)
        for key in (k1, GUESS_KEY, ""):
            raw, _ = command_mail(h.clock, key=key)
            h.fetch(raw)
        listed = c.get(f"{API}/mail/hmac-keys", headers=h.headers())
        revoked = h.revoke(c)
        raw, _ = command_mail(h.clock, key="")
        h.fetch(raw)
        listed_after = c.get(f"{API}/mail/hmac-keys", headers=h.headers())

    for label, text in (("GET /mail/hmac-keys", listed.text), ("DELETE /mail/hmac-keys", revoked.text),
                        ("GET /mail/hmac-keys(吊销后)", listed_after.text), ("agent.db", h.db_text()),
                        ("日志", caplog.text), ("活动告警", h.alerts_text()),
                        ("外发邮件", b"".join(m for _, _, m in h.smtp.sent).decode("utf-8", "replace"))):
        assert k1 not in text, f"指令钥明文出现在 {label}"
