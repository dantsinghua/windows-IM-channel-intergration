"""F-01 独立验收:WinAgent 令牌条目隔离 + 防火墙 ``lan_remote`` 输入收口 + 防火墙脚本字面量纵深防御。

只依据规格与裁决撰写:
- 00 §11.1 [CRED]:Vault 七类条目含 ``winagent/agent_token|console_token``;读仅 Agent;读记审计不记值。
- 02 §3.6 #7~#12(Vault 端点矩阵)、#17 ``POST /wa/v1/firewall/ensure``(C/I)、#45、L2196(控制台令牌只存 Vault)。
- 05 §2.2.2 L276:``winagent`` 类条目写入方 = 安装器 / WinAgent 首装,读方 = 服务侧自身。
- 01:766 局域网 IP 白名单 = CIDR 列表;04:398/846 RemoteAddress 用 CIDR 白名单、绝不放 Any / 0.0.0.0/0;04:1101 A5-19。
- 安琳 2026-11-30 F-01 裁决(``.codex/full-review-20261130/PROGRESS.md`` 第 6 条)及总控收口:
  ``lan_remote`` = 单个字符串 / 逗号串 / 字符串数组,每项 IPv4 地址或 IPv4 CIDR;拒 /0、``0.0.0.0``、关键字、IPv6、空、
  非字符串、注入字符;不加私网限制;``lan:true`` 缺值 400 不建规则;``lan:false`` 带值也校验;
  控制台不得经 HTTP 写/删令牌条目;安装器写保留;flag 视为写,Agent/控制台对令牌条目 flag 一律 403;HEAD 保留;
  新 reason ``reserved_entry``、``bad_lan_remote``。

全部令牌值为合成值。🔴 不执行任何 PowerShell / netsh / 子进程:``WinFirewall`` 的进程调用被替换为捕获器,
且 ``subprocess`` 在本文件的防火墙用例里被整体封死。
"""
from __future__ import annotations

import json
import logging
import subprocess
from typing import Any, Optional

import pytest

from qtrade_winagent.backends import FirewallRuleSpec
from qtrade_winagent.win import firewall as winfw

from tests._console_credentials import elevated_console_token
from tests.conftest import SVC_EXE, build_rig, client

SYN_AGENT = "SYNTH-AGENT-TOKEN-acc-5d1e9b0a"
SYN_CONSOLE = "SYNTH-CONSOLE-TOKEN-acc-c0ffee42"
SYN_INSTALLER = "SYNTH-INSTALLER-TOKEN-acc-77aa31"
SYN_ACCOUNT_SECRET = "SYNTH-ACCOUNT-SECRET-acc-0b5e"
TOKEN_VALUES = (SYN_AGENT, SYN_CONSOLE)
AGENT_REF, CONSOLE_REF = "winagent/agent_token", "winagent/console_token"
RULE_17610, RULE_LAN = "QTrade-WinAgent-17610-from-WSL", "QTrade-Agent-17600-LAN"
PWN = "PWNED_AS_SYSTEM_ACC"


# ============================================================== 夹具
_STD_ATTRS = set(vars(logging.LogRecord("x", 0, "", 0, "", (), None))) | {"message", "asctime"}


def record_blob(r: logging.LogRecord) -> str:
    extras = " ".join(f"{k}={v}" for k, v in vars(r).items() if k not in _STD_ATTRS)
    return f"{r.getMessage()} {extras}"


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def logs():
    """WinAgent 日志器可能不向 root 传播:收集器挂到 root 与所有已建日志器上,级别放到 DEBUG。"""
    h = _Collect()
    touched: list[tuple[logging.Logger, int]] = []
    targets = [logging.getLogger()] + [lg for lg in logging.root.manager.loggerDict.values()
                                       if isinstance(lg, logging.Logger)]
    for lg in targets:
        lg.addHandler(h)
        touched.append((lg, lg.level))
        lg.setLevel(logging.DEBUG)
    yield h
    for lg, lvl in touched:
        lg.removeHandler(h)
        lg.setLevel(lvl)


@pytest.fixture
async def trig(tmp_path):
    """装好的 WinAgent(全假后端),三把令牌换成合成值,Vault 里按首装形态放好两条令牌条目与一条普通账号条目。"""
    rig = build_rig(tmp_path)
    t = rig.deps.tokens
    t.agent, t.console, t.installer = SYN_AGENT, SYN_CONSOLE, SYN_INSTALLER
    v = rig.deps.vault
    await v.put("vault://" + AGENT_REF, SYN_AGENT, scope="winagent", owner="system", trace_id="acc-boot")
    await v.put("vault://" + CONSOLE_REF, SYN_CONSOLE, scope="winagent", owner="system", trace_id="acc-boot")
    await v.put("vault://account/qd01", json.dumps({"account": "acc-demo", "secret": SYN_ACCOUNT_SECRET}),
                scope="account", owner="console", trace_id="acc-boot")
    yield rig
    for task in rig._tasks:
        task.cancel()
    await rig.deps.hub.stop()
    rig.db.close()


async def stored(rig, ref: str) -> Optional[str]:
    """服务内部直调读(不经 HTTP,不受令牌条目保护),只用于核对存储状态。"""
    return await rig.deps.vault.read(ref, trace_id="acc-check", owner="system")


def meta(rig, name: str) -> Optional[dict[str, Any]]:
    for item in rig.deps.vault.list(include_deleted=True):
        if item["name"] == name:
            return item
    return None


def audit_dump(rig) -> str:
    rows = rig.db.query("SELECT * FROM wa_audit_log")
    return json.dumps([list(r.values()) for r in rows], ensure_ascii=False, default=str)


def assert_no_token_leak(rig, logs_h: Optional[_Collect], *responses) -> None:
    """响应体/响应头、日志、wa_audit_log 均不得出现任一令牌值(00 §11.1;02 #9「请求体不进日志、响应不回显值」)。"""
    for r in responses:
        blob = r.text + json.dumps(dict(r.headers))
        for val in TOKEN_VALUES:
            assert val not in blob, f"响应泄露令牌值:{r.request.method} {r.request.url} -> {r.status_code}"
    if logs_h is not None:
        for rec in logs_h.records:
            b = record_blob(rec)
            for val in TOKEN_VALUES:
                assert val not in b, f"日志泄露令牌值:{b[:200]}"
    dump = audit_dump(rig)
    for val in TOKEN_VALUES:
        assert val not in dump, "wa_audit_log 含令牌值"


def err_reason(r) -> Optional[str]:
    try:
        body = r.json()
    except ValueError:
        return None
    return (body.get("error") or {}).get("reason")


# 同一存储条目的不同写法(经 entry_name / URL 解码后落到同一行);以及只需「绝不泄露」的拼法变体
SAME_ENTRY_FORMS = {
    "console": [CONSOLE_REF, "vault://" + CONSOLE_REF, "winagent%2Fconsole_token"],
    "agent": [AGENT_REF, "vault://" + AGENT_REF, "winagent%2Fagent_token"],
}
SPELLING_VARIANTS = {
    "console": ["WinAgent/Console_Token", "WINAGENT/CONSOLE_TOKEN", "winagent%252Fconsole_token",
                "winagent//console_token", "/winagent/console_token", "winagent/console_token/",
                "vault:/winagent/console_token", "VAULT://winagent/console_token", "winagent\\console_token",
                "%77inagent/console_token", "winagent/./console_token", "winagent/x/../console_token"],
    "agent": ["WinAgent/Agent_Token", "winagent%252Fagent_token", "winagent//agent_token",
              "/winagent/agent_token", "VAULT://winagent/agent_token", "winagent\\agent_token"],
}
ALL_FORMS = [(k, f) for k in ("console", "agent") for f in SAME_ENTRY_FORMS[k] + SPELLING_VARIANTS[k]]
VALUE_OF = {"console": SYN_CONSOLE, "agent": SYN_AGENT}


# ============================================================== 1. 提权链断开
async def test_chain_agent_token_cannot_obtain_console_token_or_reach_powershell(trig, monkeypatch, logs):
    """F-01 原始链路:Agent 令牌读 winagent/console_token → 以控制台身份提交带单引号的 lan_remote。两步都必须断。"""
    captured = _install_ps_capture(monkeypatch)
    trig.deps.netprobe._fw = winfw.WinFirewall()                    # 真实脚本拼装 + 捕获器,不执行任何进程
    async with client(trig, token=SYN_AGENT) as c:
        r = await c.post(f"/wa/v1/vault/{CONSOLE_REF}/read", headers={"X-Trace-Id": "acc-chain-1"})
    assert r.status_code == 403, f"Agent 令牌读控制台令牌条目应 403,实际 {r.status_code}"
    assert err_reason(r) == "reserved_entry"
    stolen = SYN_CONSOLE                                         # 假设攻击者已用别的手段拿到控制台令牌
    payload = f"10.0.0.0/8'; Write-Output {PWN}; '"
    async with client(trig, token=stolen) as c:
        r2 = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": payload})
    assert r2.status_code == 400 and err_reason(r2) == "bad_lan_remote", (r2.status_code, r2.text)
    assert not any(PWN in s for s in captured.scripts), "恶意 lan_remote 到达了 PowerShell 脚本"
    assert captured.scripts == [], "lan_remote 非法时不得触发任何防火墙脚本"
    assert_no_token_leak(trig, logs, r, r2)


@pytest.mark.parametrize("which,form", ALL_FORMS, ids=[f"{k}:{f}" for k, f in ALL_FORMS])
async def test_agent_cannot_read_token_entry_under_any_spelling(trig, logs, which, form):
    """#11 读只给 Agent,但 winagent 类条目读方只有服务自身(05 L276;裁决):任何拼法都读不出令牌值。"""
    async with client(trig, token=SYN_AGENT) as c:
        r = await c.post(f"/wa/v1/vault/{form}/read", headers={"X-Trace-Id": "acc-read"})
    assert r.status_code != 200, f"{form} 读出了内容"
    assert r.status_code in (403, 404), r.status_code
    if form in SAME_ENTRY_FORMS[which]:
        assert r.status_code == 403 and err_reason(r) == "reserved_entry", (form, r.status_code, r.text)
    assert_no_token_leak(trig, logs, r)


@pytest.mark.parametrize("which", ["console", "agent"])
async def test_console_and_installer_cannot_read_token_entries(trig, logs, which):
    """#11:控制台 → 403;安装器不在 #11 令牌列 → 403。"""
    ref = CONSOLE_REF if which == "console" else AGENT_REF
    out = []
    for tok in (SYN_CONSOLE, SYN_INSTALLER):
        async with client(trig, token=tok) as c:
            r = await c.post(f"/wa/v1/vault/{ref}/read", headers={"X-Trace-Id": "acc-read-ci"})
        assert r.status_code == 403, (tok[:12], r.status_code)
        out.append(r)
    assert_no_token_leak(trig, logs, *out)


# ============================================================== 2. 令牌条目写 / 删 / flag
@pytest.mark.parametrize("which,form", [(k, f) for k in ("console", "agent") for f in SAME_ENTRY_FORMS[k]])
@pytest.mark.parametrize("role", ["agent", "console"])
async def test_agent_and_console_cannot_overwrite_token_entries(trig, logs, role, which, form):
    """#9 写:Agent/控制台写令牌条目 → 403 reserved_entry,存储值与 version 不变。"""
    tok = SYN_AGENT if role == "agent" else SYN_CONSOLE
    before = meta(trig, CONSOLE_REF if which == "console" else AGENT_REF)
    async with client(trig, token=tok) as c:
        r = await c.put(f"/wa/v1/vault/{form}", json={"value": "acc-attacker-overwrite", "scope": "winagent"})
    assert r.status_code == 403 and err_reason(r) == "reserved_entry", (r.status_code, r.text)
    ref = CONSOLE_REF if which == "console" else AGENT_REF
    assert await stored(trig, ref) == VALUE_OF[which]
    after = meta(trig, ref)
    assert after["version"] == before["version"] and after["deleted_ms"] is None
    assert_no_token_leak(trig, logs, r)


@pytest.mark.parametrize("which,form", [(k, f) for k in ("console", "agent") for f in SAME_ENTRY_FORMS[k]])
@pytest.mark.parametrize("role", ["agent", "console"])
async def test_agent_and_console_cannot_delete_token_entries(trig, logs, role, which, form):
    """#10 删:裁决——控制台不得经 HTTP 删令牌条目;Agent 同样 403。条目仍在、值不变。"""
    tok = SYN_AGENT if role == "agent" else SYN_CONSOLE
    async with client(trig, token=tok) as c:
        r = await c.delete(f"/wa/v1/vault/{form}")
    assert r.status_code == 403 and err_reason(r) == "reserved_entry", (r.status_code, r.text)
    ref = CONSOLE_REF if which == "console" else AGENT_REF
    assert meta(trig, ref)["deleted_ms"] is None
    assert await stored(trig, ref) == VALUE_OF[which]
    assert_no_token_leak(trig, logs, r)


@pytest.mark.parametrize("which,form", [(k, f) for k in ("console", "agent") for f in SAME_ENTRY_FORMS[k]])
@pytest.mark.parametrize("role", ["agent", "console"])
async def test_agent_and_console_cannot_flag_token_entries(trig, logs, role, which, form):
    """#12 flag 视为写(总控收口):Agent/控制台对令牌条目一律 403;suspect 不变。"""
    tok = SYN_AGENT if role == "agent" else SYN_CONSOLE
    async with client(trig, token=tok) as c:
        r = await c.post(f"/wa/v1/vault/{form}/flag", json={"suspect": True})
    assert r.status_code == 403, (r.status_code, r.text)
    if role == "agent":                                       # 控制台本就不在 #12 令牌列,reason 可为角色不符
        assert err_reason(r) == "reserved_entry", r.text
    ref = CONSOLE_REF if which == "console" else AGENT_REF
    assert meta(trig, ref)["suspect"] is False
    assert_no_token_leak(trig, logs, r)


@pytest.mark.parametrize("ref", [CONSOLE_REF, AGENT_REF])
async def test_installer_write_to_token_entry_is_kept(trig, logs, ref):
    """裁决:安装器经 HTTP 写令牌条目的路径本批保留 —— 204,值更新、version+1;响应不回显值。"""
    new_val = "SYNTH-ROTATED-acc-" + ref.split("/")[1]
    before = meta(trig, ref)["version"]
    async with client(trig, token=SYN_INSTALLER) as c:
        r = await c.put(f"/wa/v1/vault/{ref}", json={"value": new_val, "scope": "winagent"})
    assert r.status_code == 204, (r.status_code, r.text)
    assert new_val not in r.text
    assert await stored(trig, ref) == new_val
    assert meta(trig, ref)["version"] == before + 1
    for rec in logs.records:
        assert new_val not in record_blob(rec), "安装器写入的令牌值进了日志"
    assert new_val not in audit_dump(trig)
    assert_no_token_leak(trig, logs, r)


async def test_installer_cannot_delete_token_entry(trig, logs):
    """#10 令牌列 A/C,安装器不在其中 → 403;条目仍在。"""
    async with client(trig, token=SYN_INSTALLER) as c:
        r = await c.delete(f"/wa/v1/vault/{CONSOLE_REF}")
    assert r.status_code == 403
    assert await stored(trig, CONSOLE_REF) == SYN_CONSOLE
    assert_no_token_leak(trig, logs, r)


@pytest.mark.parametrize("tok", [SYN_AGENT, SYN_CONSOLE], ids=["agent", "console"])
async def test_head_and_list_on_token_entries_remain_and_never_show_values(trig, logs, tok):
    """#8 HEAD 保留(总控收口);#7 列表只回元数据无值。"""
    async with client(trig, token=tok) as c:
        h1 = await c.head(f"/wa/v1/vault/{CONSOLE_REF}")
        h2 = await c.head(f"/wa/v1/vault/{AGENT_REF}")
        lst = await c.get("/wa/v1/vault", params={"scope": "winagent"})
    assert h1.status_code == 200 and h2.status_code == 200
    assert h1.content == b"" and h2.content == b""
    assert lst.status_code == 200
    items = lst.json()["items"]
    assert {i["name"] for i in items} >= {CONSOLE_REF, AGENT_REF}
    assert all("value" not in i for i in items)
    assert_no_token_leak(trig, logs, h1, h2, lst)


async def test_tokens_still_authenticate_after_all_denied_attempts(trig):
    """被拒的写/删/flag 不得把在用令牌弄坏:之后两把令牌照常鉴权。"""
    async with client(trig, token=SYN_AGENT) as c:
        await c.put(f"/wa/v1/vault/{CONSOLE_REF}", json={"value": "x", "scope": "winagent"})
        await c.delete(f"/wa/v1/vault/{AGENT_REF}")
    async with client(trig, token=SYN_CONSOLE) as c:
        await c.delete(f"/wa/v1/vault/{CONSOLE_REF}")
    async with client(trig, token=SYN_AGENT) as c:
        assert (await c.get("/wa/v1/vault")).status_code == 200
    async with client(trig, token=SYN_CONSOLE) as c:
        assert (await c.get("/wa/v1/vault")).status_code == 200


# ---------------------------------------------------------------- 普通条目行为不变
async def test_ordinary_entry_matrix_unchanged(trig, logs):
    """#7~#12 对普通条目:Agent 读(须 X-Trace-Id)/写/删/flag 可用;控制台写/删可用、读 403;安装器可写。"""
    ref = "account/qd01"
    async with client(trig, token=SYN_AGENT) as c:
        r_read = await c.post(f"/wa/v1/vault/{ref}/read", headers={"X-Trace-Id": "acc-ord-1"})
        assert r_read.status_code == 200
        assert json.loads(r_read.json()["value"])["secret"] == SYN_ACCOUNT_SECRET
        r_notrace = await c.post(f"/wa/v1/vault/{ref}/read")
        assert r_notrace.status_code == 400
        assert (await c.post(f"/wa/v1/vault/{ref}/flag", json={"suspect": True})).status_code == 204
        assert meta(trig, ref)["suspect"] is True
        assert (await c.put("/wa/v1/vault/mail/smtp", json={"value": "acc-smtp", "scope": "mail"})).status_code == 204
        assert (await c.delete("/wa/v1/vault/mail/smtp")).status_code == 204
    async with client(trig, token=SYN_CONSOLE) as c:
        assert (await c.post(f"/wa/v1/vault/{ref}/read", headers={"X-Trace-Id": "acc-ord-2"})).status_code == 403
        assert (await c.put("/wa/v1/vault/asr/key", json={"value": "acc-asr", "scope": "asr"})).status_code == 204
        assert (await c.delete("/wa/v1/vault/asr/key")).status_code == 204
        assert (await c.put("/wa/v1/vault/vault://webhook/ops", json={"value": "acc-wh", "scope": "webhook"})
                ).status_code == 204
    assert await stored(trig, "webhook/ops") == "acc-wh"
    async with client(trig, token=SYN_INSTALLER) as c:
        assert (await c.put("/wa/v1/vault/api/ops-bot", json={"value": "acc-api", "scope": "api"})).status_code == 204
    # 与令牌条目「相似但不是」的名字不受保留名影响
    async with client(trig, token=SYN_CONSOLE) as c:
        r = await c.put("/wa/v1/vault/winagent/console_token_note", json={"value": "acc-n", "scope": "winagent"})
    assert r.status_code == 204
    assert_no_token_leak(trig, logs, r_read, r_notrace, r)


async def test_ordinary_read_is_audited_without_value(trig):
    """00 §11.1:读操作记审计(不记值)。"""
    async with client(trig, token=SYN_AGENT) as c:
        r = await c.post("/wa/v1/vault/account/qd01/read", headers={"X-Trace-Id": "acc-audit-1"})
    assert r.status_code == 200
    dump = audit_dump(trig)
    assert "vault.read" in dump and "acc-audit-1" in dump
    assert SYN_ACCOUNT_SECRET not in dump


# ============================================================== 3. lan_remote(#17 + 裁决)
VALID_LAN = [
    ("single_cidr", "192.168.1.0/24", ["192.168.1.0/24"]),
    ("single_addr", "192.168.1.20", ["192.168.1.20"]),
    ("public_addr_no_private_limit", "203.0.113.7", ["203.0.113.7"]),
    ("comma_string", "192.168.1.0/24,10.20.0.0/16,172.16.5.9", ["192.168.1.0/24", "10.20.0.0/16", "172.16.5.9"]),
    ("array", ["192.168.1.0/24", "10.0.0.5"], ["192.168.1.0/24", "10.0.0.5"]),
    ("host_32", "10.1.2.3/32", ["10.1.2.3/32"]),
]


def _items(remote: str) -> list[str]:
    return [x.strip() for x in str(remote).split(",")]


@pytest.mark.parametrize("role", ["elevated-console", "installer"])
@pytest.mark.parametrize("case,value,expect", VALID_LAN, ids=[c[0] for c in VALID_LAN])
async def test_valid_lan_remote_creates_lan_rule_with_exact_cidrs(trig, role, case, value, expect):
    tok = SYN_INSTALLER if role == "installer" else await elevated_console_token(trig)
    async with client(trig, token=tok) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": value})
    assert r.status_code == 200, (r.status_code, r.text)
    body = r.json()
    assert body["rule_name"] == RULE_17610
    assert body["lan"]["rule_name"] == RULE_LAN and body["lan"]["result"] == "created"
    rule = trig.firewall.rules[RULE_LAN]
    assert _items(rule.remote_address) == expect
    assert rule.local_port == 17600 and rule.program == SVC_EXE
    assert rule.remote_address.lower() not in ("any", "0.0.0.0/0")
    assert RULE_17610 in trig.firewall.rules


async def test_lan_false_with_valid_value_does_not_create_lan_rule(trig):
    async with client(trig, token=SYN_CONSOLE) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": False, "lan_remote": "192.168.1.0/24"})
    assert r.status_code == 200
    assert RULE_LAN not in trig.firewall.rules and RULE_17610 in trig.firewall.rules


INVALID_LAN = [
    ("slash0", "0.0.0.0/0"), ("slash0_other", "10.0.0.0/0"), ("unspecified", "0.0.0.0"),
    ("unspecified_32", "0.0.0.0/32"),
    ("kw_any", "Any"), ("kw_any_lower", "any"), ("kw_localsubnet", "LocalSubnet"), ("kw_internet", "Internet"),
    ("kw_intranet", "Intranet"), ("kw_dns", "DNS"), ("kw_dhcp", "DHCP"), ("kw_defaultgateway", "DefaultGateway"),
    ("kw_star", "*"),
    ("ipv6_any", "::/0"), ("ipv6_addr", "fe80::1"), ("ipv6_cidr", "2001:db8::/32"), ("ipv4_mapped", "::ffff:10.0.0.1"),
    ("empty", ""), ("blank", "   "), ("empty_item", "10.0.0.0/8,"), ("empty_array", []), ("array_empty_str", [""]),
    ("int", 123), ("float", 1.5), ("bool", True), ("object", {"cidr": "10.0.0.0/8"}), ("array_int", [10]),
    ("array_nested", [["10.0.0.0/8"]]), ("array_null", [None]),
    ("bad_octet", "256.1.1.1"), ("bad_prefix", "10.0.0.0/33"), ("range", "10.0.0.1-10.0.0.9"),
    ("hostname", "evil.example.com"),
    ("inj_quote", f"10.0.0.0/8'; Write-Output {PWN}; '"),
    ("inj_smart_quote", f"10.0.0.0/8\u2019; Write-Output {PWN}; \u2018"),
    ("inj_low9_quote", f"10.0.0.0/8\u201a; Write-Output {PWN}; \u201b"),
    ("inj_dquote", '10.0.0.0/8"; Write-Output PWN; "'),
    ("inj_semicolon", "10.0.0.1;calc"), ("inj_newline", "10.0.0.1\nWrite-Output x"), ("inj_cr", "10.0.0.1\rx"),
    ("inj_subexpr", "10.0.0.1$(calc)"), ("inj_var", "$env:COMPUTERNAME"), ("inj_backtick", "10.0.0.1`n"),
    ("inj_pipe", "10.0.0.1|calc"), ("inj_amp", "10.0.0.1&calc"), ("inj_space_cmd", "10.0.0.1 -Action Block"),
    ("inj_nul", "10.0.0.1\x00"), ("inj_in_array", ["10.0.0.0/8", "10.0.0.1'; calc; '"]),
    ("mixed_valid_and_any", "10.0.0.0/8,Any"), ("mixed_valid_and_slash0", ["192.168.0.0/16", "0.0.0.0/0"]),
    ("mixed_valid_and_ipv6", "10.0.0.0/8,::1"),
]


@pytest.mark.parametrize("lan", [True, False], ids=["lan_true", "lan_false"])
@pytest.mark.parametrize("tok", [SYN_CONSOLE, SYN_INSTALLER], ids=["console", "installer"])
@pytest.mark.parametrize("case,value", INVALID_LAN, ids=[c[0] for c in INVALID_LAN])
async def test_invalid_lan_remote_rejected_and_no_rule_touched(trig, tok, lan, case, value):
    """非法 lan_remote:400 INVALID_ARGS reason=bad_lan_remote,且 17610/17600 任何规则都不建、不改。"""
    async with client(trig, token=tok) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": lan, "lan_remote": value})
    assert r.status_code == 400, (case, r.status_code, r.text)
    assert r.json()["code"] == "INVALID_ARGS" and err_reason(r) == "bad_lan_remote", r.text
    assert trig.firewall.rules == {} and trig.firewall.calls == [], trig.firewall.calls


@pytest.mark.parametrize("body", [{"lan": True}, {"lan": True, "lan_remote": None}], ids=["missing", "null"])
async def test_lan_true_without_value_is_400_and_builds_nothing(trig, body):
    async with client(trig, token=SYN_CONSOLE) as c:
        r = await c.post("/wa/v1/firewall/ensure", json=body)
    assert r.status_code == 400 and err_reason(r) == "bad_lan_remote", r.text
    assert trig.firewall.rules == {} and trig.firewall.calls == []


async def test_invalid_lan_remote_does_not_alter_existing_rules(trig):
    """规则已存在时提交非法值:既有两条规则原样保留(不改、不删)。"""
    async with client(trig, token=await elevated_console_token(trig)) as c:
        ok = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": "192.168.1.0/24"})
        assert ok.status_code == 200
        snapshot = dict(trig.firewall.rules)
        n_calls = len(trig.firewall.calls)
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": "0.0.0.0/0"})
    assert r.status_code == 400
    assert trig.firewall.rules == snapshot and len(trig.firewall.calls) == n_calls


@pytest.mark.parametrize("tok", [SYN_CONSOLE, SYN_INSTALLER], ids=["console", "installer"])
@pytest.mark.parametrize("send", ["empty_object", "no_body"])
async def test_main_path_without_lan_unchanged(trig, tok, send):
    """安装器 WINAGENT_INSTALLED 后 / P-ENV 修复:不带 lan → 建 17610(WSL 子网,非 Any),不建 LAN 规则;再调 unchanged。"""
    async with client(trig, token=tok) as c:
        kw: dict[str, Any] = {"json": {}} if send == "empty_object" else {}
        r1 = await c.post("/wa/v1/firewall/ensure", **kw)
        r2 = await c.post("/wa/v1/firewall/ensure", **kw)
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    b1, b2 = r1.json(), r2.json()
    assert b1["result"] == "created" and b2["result"] == "unchanged"
    assert b1["rule_name"] == RULE_17610 and "lan" not in b1
    rule = trig.firewall.rules[RULE_17610]
    assert rule.local_port == 17610 and rule.program == SVC_EXE
    assert rule.remote_address not in ("Any", "any", "0.0.0.0/0") and b1["remote_address"] == rule.remote_address
    assert RULE_LAN not in trig.firewall.rules


async def test_agent_token_cannot_call_firewall_ensure(trig):
    """#17 令牌列 C/I;Agent 不碰防火墙。"""
    async with client(trig, token=SYN_AGENT) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": "192.168.1.0/24"})
    assert r.status_code == 403
    assert trig.firewall.rules == {}


async def test_lan_delete_pairs_with_ensure(trig):
    """#45 ?lan=1 同删 LAN 规则(与 #17 成对),确保收口没影响删除入口。"""
    async with client(trig, token=await elevated_console_token(trig)) as c:
        assert (await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": "10.9.0.0/16"})).status_code == 200
        r = await c.delete("/wa/v1/firewall", params={"lan": 1})
    assert r.status_code == 200
    assert r.json()["lan"]["result"] == "removed"
    assert RULE_LAN not in trig.firewall.rules and RULE_17610 not in trig.firewall.rules


# ============================================================== 4. 纵深防御:防火墙脚本里插值字段只能是一个字面量
SQ = "'\u2018\u2019\u201a\u201b"                                  # PowerShell 认作单引号的五个字符


def ps_split(script: str) -> tuple[str, list[str]]:
    """极简 PowerShell 词法:把单引号字面量抽成占位符,返回(骨架, 字面量值列表)。

    单引号串内只有「两个连续单引号类字符 = 一个字面单引号」这一条转义;``$``、反引号、双引号、换行都不展开。
    字面量之外遇到反引号按转义处理(跳过下一个字符)。
    """
    skel: list[str] = []
    lits: list[str] = []
    i, n = 0, len(script)
    while i < n:
        ch = script[i]
        if ch == "`" and i + 1 < n:
            skel.append(script[i:i + 2])
            i += 2
            continue
        if ch in SQ:
            j, val = i + 1, []
            while True:
                if j >= n:
                    raise AssertionError(f"未闭合的单引号字面量:{script!r}")
                if script[j] in SQ:
                    if j + 1 < n and script[j + 1] in SQ:
                        val.append(script[j])
                        j += 2
                        continue
                    break
                val.append(script[j])
                j += 1
            lits.append("".join(val))
            skel.append("\x00LIT\x00")
            i = j + 1
            continue
        skel.append(ch)
        i += 1
    return "".join(skel), lits


def remote_literals(script: str) -> list[str]:
    """取 ``-RemoteAddress`` 后紧跟的逗号连接字面量数组。"""
    skel, lits = ps_split(script)
    parts = skel.split("\x00LIT\x00")
    idx = next(k for k, part in enumerate(parts) if part.endswith("-RemoteAddress "))
    out = [lits[idx]]
    while parts[idx + 1] == ",":
        idx += 1
        out.append(lits[idx])
    return out


class _Capture:
    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.exists: dict[str, bool] = {}
        self.existing_json = json.dumps({"program": "C:\\old.exe", "port": 1, "protocol": "TCP", "alias": "old",
                                         "remote": "1.1.1.1", "profile": "Any", "direction": "Inbound",
                                         "action": "Allow"})


def _install_ps_capture(monkeypatch, *, rule_exists: bool = False) -> _Capture:
    """替换 WinFirewall 的进程调用:只记录脚本文本、按脚本开头回放结果;任何真实子进程调用直接失败。"""
    cap = _Capture()

    def fake_run_text(args, *, timeout, check=False):
        args = list(args)
        assert args[:-1] == ["powershell", "-NoProfile", "-NonInteractive", "-Command"], args
        script = args[-1]
        cap.scripts.append(script)
        name = ps_split(script)[1][0]                         # 每条脚本第一个字面量都是 -DisplayName
        exists = cap.exists.setdefault(name, rule_exists)
        out = ""
        if script.startswith("$r=Get-NetFirewallRule"):
            out = cap.existing_json if exists else ""
        elif script.startswith(("New-NetFirewallRule", "Set-NetFirewallRule")):
            cap.exists[name] = True
        elif "-PolicyStore ActiveStore" in script:
            out = "rule"
        elif script.startswith("Remove-NetFirewallRule"):
            cap.exists[name] = False
        return subprocess.CompletedProcess(args, 0, out, "")

    def forbid(*a, **k):
        raise AssertionError("验收用例禁止启动任何真实进程")

    monkeypatch.setattr(winfw, "run_text", fake_run_text)
    monkeypatch.setattr(winfw, "require_windows", lambda what: None)
    monkeypatch.setattr(subprocess, "run", forbid)
    monkeypatch.setattr(subprocess, "Popen", forbid)
    return cap


EVIL_BITS = ["'", "\u2018", "\u2019", "\u201a", "\u201b", "''", "$(calc)", "$env:X", "`n", "`'", ";", "\"",
             "\u201c", "\n", "\r\n", "#", "|", "&", " -Action Block ", "@'", "'@"]


def evil(tag: str) -> str:
    return f"{tag}" + "".join(EVIL_BITS) + f"; Write-Output {PWN} #'"


FIELDS = ("name", "program", "interface_alias", "remote_address", "protocol", "direction", "action", "profile")


def _spec(vals: dict[str, str]) -> FirewallRuleSpec:
    return FirewallRuleSpec(name=vals["name"], program=vals["program"], local_port=17610,
                            interface_alias=vals["interface_alias"], remote_address=vals["remote_address"],
                            protocol=vals["protocol"], direction=vals["direction"], action=vals["action"],
                            profile=vals["profile"])


def _run_all_paths(monkeypatch, spec: FirewallRuleSpec) -> list[str]:
    """依次走 新建 / 更新 / 删除 三条路径,返回全部脚本。"""
    scripts: list[str] = []
    for exists in (False, True):
        cap = _install_ps_capture(monkeypatch, rule_exists=exists)
        winfw.WinFirewall().put_rule(spec)
        scripts += cap.scripts
    cap = _install_ps_capture(monkeypatch, rule_exists=True)
    winfw.WinFirewall().delete_rule(spec.name)
    scripts += cap.scripts
    return scripts


def test_every_interpolated_field_is_exactly_one_literal(monkeypatch):
    """每个字符串字段都塞满引号类字符/展开/分隔/换行:脚本骨架与良性输入逐字相同,且字面量逐个还原为原值。"""
    benign = {f: f"F_{f}" for f in FIELDS}
    benign["remote_address"] = "F_remote"
    hostile = {f: evil(f"E_{f}") for f in FIELDS}
    hostile["remote_address"] = evil("E_remote").replace(",", "")
    good = _run_all_paths(monkeypatch, _spec(benign))
    bad = _run_all_paths(monkeypatch, _spec(hostile))
    assert len(good) == len(bad) and len(good) >= 6, (len(good), len(bad))
    back = {v: hostile[k] for k, v in benign.items()}
    for g, b in zip(good, bad):
        g_skel, g_lits = ps_split(g)
        b_skel, b_lits = ps_split(b)
        assert b_skel == g_skel, f"插值改变了脚本结构:\n良性 {g!r}\n恶意 {b!r}"
        assert b_lits == [back.get(x, x) for x in g_lits], "字面量未逐字还原为原字段值"
        outside = b_skel.replace("\x00LIT\x00", "")
        assert PWN not in outside


def test_remote_address_list_items_each_one_literal(monkeypatch):
    """-RemoteAddress 收 string[]:逗号分隔的每一项各自是一个完整字面量,项内引号不越界。"""
    benign = {f: f"F_{f}" for f in FIELDS}
    hostile = dict(benign)
    benign["remote_address"] = "R1,R2,R3"
    hostile["remote_address"] = ",".join(evil(f"E_r{i}").replace(",", "") for i in range(3))
    good = _run_all_paths(monkeypatch, _spec(benign))
    bad = _run_all_paths(monkeypatch, _spec(hostile))
    items = hostile["remote_address"].split(",")
    back = {"R1": items[0], "R2": items[1], "R3": items[2]}
    for g, b in zip(good, bad):
        g_skel, g_lits = ps_split(g)
        b_skel, b_lits = ps_split(b)
        assert b_skel == g_skel, f"\n良性 {g!r}\n恶意 {b!r}"
        assert b_lits == [back.get(x, x) for x in g_lits]


async def test_http_valid_lan_reaches_powershell_as_literal_array(trig, monkeypatch):
    """经 HTTP 合法 lan_remote 走真实脚本拼装:LAN 规则脚本的 -RemoteAddress 就是所填 CIDR 的字面量数组。"""
    cap = _install_ps_capture(monkeypatch)
    trig.deps.netprobe._fw = winfw.WinFirewall()
    async with client(trig, token=await elevated_console_token(trig)) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={"lan": True, "lan_remote": ["192.168.1.0/24", "10.0.0.5"]})
    assert r.status_code == 200, r.text
    new_lan = [s for s in cap.scripts if s.startswith("New-NetFirewallRule") and RULE_LAN in s]
    assert len(new_lan) == 1, cap.scripts
    assert remote_literals(new_lan[0]) == ["192.168.1.0/24", "10.0.0.5"]


async def test_http_main_path_still_builds_17610_script(trig, monkeypatch):
    """不带 lan 的主路径经真实脚本拼装:建 17610 规则,RemoteAddress = WSL 子网字面量;无 LAN 脚本。"""
    cap = _install_ps_capture(monkeypatch)
    trig.deps.netprobe._fw = winfw.WinFirewall()
    async with client(trig, token=SYN_INSTALLER) as c:
        r = await c.post("/wa/v1/firewall/ensure", json={})
    assert r.status_code == 200 and r.json()["result"] == "created", r.text
    new = [s for s in cap.scripts if s.startswith("New-NetFirewallRule")]
    assert len(new) == 1 and RULE_17610 in new[0] and RULE_LAN not in new[0]
    remote = remote_literals(new[0])
    assert remote == [r.json()["remote_address"]] and remote[0] not in ("Any", "0.0.0.0/0")
