"""F-01b / F-01c:WinAgent 自身两把令牌的 Vault 条目经 HTTP 不可读、不可覆盖、不可删(2026-11-30 整改 T2)。

规格依据(行号为 2026-11-30 main@747d894 文档):
- 05 §2.2.2 条目表 L276:``winagent`` 类 = ``agent_token / console_token``,**谁写 = 安装器 / WinAgent 首装**,
  **谁读 = 服务侧自身**(签发/校验令牌)。Agent 不是读方,Agent 与控制台都不是写方。
- 00 §11.1 [CRED] L425 / 02 L549:Agent 令牌「只解锁调 ``/wa/v1`` 这件事」;轮换经安装器/修复模式重写。
- 02 L2196:控制台**不生成、不持久化**令牌(只经命名管道领一次内存副本)。
- 02 §3.6 L1951:所有调用记 ``wa_audit_log``;#11 L1965 读记审计与 ``read_count``;#9 L1963 请求体不进日志、响应不回显值。
- 02 §3.6 #9 L1963(PUT = A/C/I)、#10 L1964(DELETE = A/C)、#11 L1965(read 仅 A)是**通用**端点矩阵;
  05 L276 对 ``winagent`` 类另有收窄。

接口约定(给实现方):被拒一律 ``403``,``code=FORBIDDEN``,``error.reason="reserved_entry"``;
``wa_audit_log`` 记一行 ``result=FORBIDDEN``、``target=<条目名>``;响应、日志、审计都不含令牌值。
测试里的令牌值全部是 ``tests.conftest`` 的合成假值。
"""
from __future__ import annotations

import logging

import pytest

from tests.conftest import AGENT_TOKEN, CONSOLE_TOKEN, INSTALLER_TOKEN, client

TOKEN_ENTRIES = {
    "winagent/agent_token": AGENT_TOKEN,
    "winagent/console_token": CONSOLE_TOKEN,
}
RESERVED_REASON = "reserved_entry"


async def _seed_token_entries(rig) -> None:
    """模拟服务首装 ``load_tokens``:两把令牌由服务自身(owner=system)写进 Vault。"""
    for name, value in TOKEN_ENTRIES.items():
        await rig.deps.vault.put(name, value, scope="winagent", owner="system", trace_id="seed")


def _assert_reserved_refusal(r, name: str) -> None:
    assert r.status_code == 403, f"{name}: 期望 403,实际 {r.status_code}"      # 不打印响应体:失败时它可能就是令牌值
    body = r.json()
    assert body["ok"] is False and body["code"] == "FORBIDDEN"
    assert body["error"]["reason"] == RESERVED_REASON


def _assert_no_token_value_leaked(rig, caplog, *, response_text: str) -> None:
    for value in TOKEN_ENTRIES.values():
        assert value not in response_text, "响应回显了令牌值"
        for rec in caplog.records:
            assert value not in rec.getMessage(), "日志正文含令牌值"
            assert value not in repr(rec.__dict__), "日志 extra 含令牌值"
        for row in rig.db.query("SELECT * FROM wa_audit_log"):
            assert value not in repr(row), "审计行含令牌值"


def _row(rig, name: str):
    return rig.db.one("SELECT * FROM vault_index WHERE name=?", (name,))


# ---------------------------------------------------------------- 读(F-01b)
@pytest.mark.parametrize("name", sorted(TOKEN_ENTRIES))
async def test_agent_read_of_winagent_token_entry_is_forbidden(rig, caplog, name):
    caplog.set_level(logging.DEBUG)
    await _seed_token_entries(rig)
    async with client(rig, token=AGENT_TOKEN) as c:
        r = await c.post(f"/wa/v1/vault/{name}/read", headers={"X-Trace-Id": "T-F01B"})
    _assert_reserved_refusal(r, name)
    assert "value" not in r.json()
    _assert_no_token_value_leaked(rig, caplog, response_text=r.text)
    assert _row(rig, name)["read_count"] == 0, "被拒的读不应真正解密(read_count 不应增加)"
    rows = rig.db.query("SELECT * FROM wa_audit_log WHERE action='vault.read' AND target=?", (name,))
    assert any(row["result"] == "FORBIDDEN" and row["actor"] == "agent" for row in rows), rows


@pytest.mark.parametrize("path", [
    "/wa/v1/vault/vault://winagent/console_token/read",          # entry_name 会剥掉 vault:// 前缀
    "/wa/v1/vault/winagent%2Fconsole_token/read",                # 百分号编码的斜杠
])
async def test_agent_read_bypass_spellings_are_forbidden(rig, caplog, path):
    """保留名判断须在规范化(``entry_name``)之后做,否则换个拼法就绕过。"""
    caplog.set_level(logging.DEBUG)
    await _seed_token_entries(rig)
    async with client(rig, token=AGENT_TOKEN) as c:
        r = await c.post(path, headers={"X-Trace-Id": "T-F01B-ALIAS"})
    _assert_reserved_refusal(r, path)
    _assert_no_token_value_leaked(rig, caplog, response_text=r.text)
    assert _row(rig, "winagent/console_token")["read_count"] == 0


@pytest.mark.parametrize("name,value,scope", [
    ("account/qd01", '{"account":"a","secret":"synthetic-pw"}', "account"),
    ("mail/hmac/cmd/ops", "synthetic-hmac", "mail"),
    ("api/ops-bot", "synthetic-api-secret", "api"),
    ("asr/key", "synthetic-asr", "asr"),
])
async def test_agent_still_reads_ordinary_entries(rig, name, value, scope):
    """00 §11.1 L425 / 05 L272-277:普通条目仍由 Agent 经 #11 读出(合法路径不变)。"""
    await _seed_token_entries(rig)
    async with client(rig, token=AGENT_TOKEN) as c:
        assert (await c.put(f"/wa/v1/vault/{name}", json={"value": value, "scope": scope})).status_code == 204
        r = await c.post(f"/wa/v1/vault/{name}/read", headers={"X-Trace-Id": "T-OK"})
    assert r.status_code == 200 and r.json() == {"value": value}


# ---------------------------------------------------------------- 写 / 删(F-01c)
@pytest.mark.parametrize("token", [AGENT_TOKEN, CONSOLE_TOKEN], ids=["agent", "console"])
@pytest.mark.parametrize("name", sorted(TOKEN_ENTRIES))
async def test_http_overwrite_of_token_entry_is_forbidden(rig, caplog, token, name):
    caplog.set_level(logging.DEBUG)
    await _seed_token_entries(rig)
    forged = "forged-token-value-synthetic-0001"
    async with client(rig, token=token) as c:
        r = await c.put(f"/wa/v1/vault/{name}", json={"value": forged, "scope": "winagent"})
    _assert_reserved_refusal(r, name)
    assert _row(rig, name)["version"] == 1, "被拒的写不应 version+1"
    assert await rig.deps.vault.read(name, trace_id="check", owner="system") == TOKEN_ENTRIES[name]
    _assert_no_token_value_leaked(rig, caplog, response_text=r.text)


@pytest.mark.parametrize("token", [AGENT_TOKEN, CONSOLE_TOKEN], ids=["agent", "console"])
async def test_http_overwrite_bypass_spelling_is_forbidden(rig, token):
    await _seed_token_entries(rig)
    async with client(rig, token=token) as c:
        r = await c.put("/wa/v1/vault/vault://winagent/console_token",
                        json={"value": "forged-token-value-synthetic-0002", "scope": "winagent"})
    _assert_reserved_refusal(r, "vault://winagent/console_token")
    assert await rig.deps.vault.read("winagent/console_token", trace_id="check", owner="system") == CONSOLE_TOKEN


@pytest.mark.parametrize("token", [AGENT_TOKEN, CONSOLE_TOKEN], ids=["agent", "console"])
@pytest.mark.parametrize("name", sorted(TOKEN_ENTRIES))
async def test_http_delete_of_token_entry_is_forbidden(rig, token, name):
    await _seed_token_entries(rig)
    async with client(rig, token=token) as c:
        r = await c.delete(f"/wa/v1/vault/{name}")
    _assert_reserved_refusal(r, name)
    assert rig.deps.vault.exists(name) and _row(rig, name)["deleted_ms"] is None


@pytest.mark.parametrize("name", sorted(TOKEN_ENTRIES))
async def test_installer_may_still_write_token_entries(rig, name):
    """05 L276「谁写 = 安装器 / WinAgent 首装」+ 02 L549「轮换经安装器/修复模式重写」:安装器 PUT 保留。"""
    await _seed_token_entries(rig)
    rotated = "rotated-token-value-synthetic-0003"
    async with client(rig, token=INSTALLER_TOKEN) as c:
        r = await c.put(f"/wa/v1/vault/{name}", json={"value": rotated, "scope": "winagent"})
    assert r.status_code == 204 and rotated not in r.text
    assert _row(rig, name)["version"] == 2
    assert await rig.deps.vault.read(name, trace_id="check", owner="system") == rotated


@pytest.mark.parametrize("token", [AGENT_TOKEN, CONSOLE_TOKEN], ids=["agent", "console"])
async def test_ordinary_entries_still_writable_and_deletable(rig, token):
    """02 #9/#10 通用矩阵(A/C 可写可删)对普通条目不变。"""
    await _seed_token_entries(rig)
    async with client(rig, token=token) as c:
        assert (await c.put("/wa/v1/vault/mail/smtp", json={"value": "synthetic-smtp", "scope": "mail"})).status_code == 204
        assert (await c.put("/wa/v1/vault/mail/smtp", json={"value": "synthetic-smtp-2", "scope": "mail"})).status_code == 204
        assert (await c.delete("/wa/v1/vault/mail/smtp")).status_code == 204
    assert _row(rig, "mail/smtp")["version"] == 2 and _row(rig, "mail/smtp")["deleted_ms"] is not None


# ---------------------------------------------------------------- 补充:flag 算写、HEAD 保留(总控 2026-11-30 21:59 收口,PROGRESS.md 第 6 条)
async def _set_suspect(rig, name: str, suspect: bool) -> None:
    rig.deps.vault.flag(name, suspect=suspect, owner="system", trace_id="seed")


@pytest.mark.parametrize("suspect_before,body", [
    pytest.param(False, {"suspect": True}, id="mark-suspect"),
    pytest.param(True, {"suspect": False}, id="clear-suspect"),
])
@pytest.mark.parametrize("name", sorted(TOKEN_ENTRIES))
async def test_agent_flag_of_token_entry_is_forbidden_and_suspect_unchanged(rig, name, suspect_before, body):
    await _seed_token_entries(rig)
    await _set_suspect(rig, name, suspect_before)
    async with client(rig, token=AGENT_TOKEN) as c:
        r = await c.post(f"/wa/v1/vault/{name}/flag", json=body)
    _assert_reserved_refusal(r, name)
    assert bool(_row(rig, name)["suspect"]) is suspect_before, "被拒的 flag 改了 suspect"
    rows = rig.db.query("SELECT * FROM wa_audit_log WHERE action='vault.flag' AND target=?", (name,))
    assert any(row["result"] == "FORBIDDEN" and row["actor"] == "agent" for row in rows), rows


async def test_agent_flag_bypass_spelling_is_forbidden(rig):
    await _seed_token_entries(rig)
    async with client(rig, token=AGENT_TOKEN) as c:
        r = await c.post("/wa/v1/vault/vault://winagent/console_token/flag", json={"suspect": True})
    _assert_reserved_refusal(r, "vault://winagent/console_token")
    assert not _row(rig, "winagent/console_token")["suspect"]


@pytest.mark.parametrize("name", sorted(TOKEN_ENTRIES))
async def test_console_flag_of_token_entry_is_forbidden_and_suspect_unchanged(rig, name):
    """控制台:收口要求 403;02 #12 L1966 矩阵本就只收 A,故 reason 可以是角色拒绝或 ``reserved_entry``。"""
    await _seed_token_entries(rig)
    async with client(rig, token=CONSOLE_TOKEN) as c:
        r = await c.post(f"/wa/v1/vault/{name}/flag", json={"suspect": True})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    assert r.json()["error"]["reason"] in (RESERVED_REASON, "token_role_not_allowed")
    assert not _row(rig, name)["suspect"]


async def test_agent_flag_of_ordinary_entry_still_works(rig):
    """02 #12 L1966:登录报密码错时 Agent 标 suspect,普通条目照旧。"""
    await _seed_token_entries(rig)
    async with client(rig, token=AGENT_TOKEN) as c:
        await c.put("/wa/v1/vault/account/qd01", json={"value": "synthetic-pw", "scope": "account"})
        assert (await c.post("/wa/v1/vault/account/qd01/flag", json={"suspect": True})).status_code == 204
    assert _row(rig, "account/qd01")["suspect"]


@pytest.mark.parametrize("token", [AGENT_TOKEN, CONSOLE_TOKEN], ids=["agent", "console"])
@pytest.mark.parametrize("name", sorted(TOKEN_ENTRIES))
async def test_head_of_token_entry_is_kept_and_leaks_nothing(rig, token, name):
    """收口:HEAD 保留现状(#8 L1962 存在性,条目名固定、不泄露秘密)。"""
    await _seed_token_entries(rig)
    async with client(rig, token=token) as c:
        r = await c.request("HEAD", f"/wa/v1/vault/{name}")
    assert r.status_code == 200 and r.content == b""
    assert TOKEN_ENTRIES[name] not in repr(dict(r.headers))
    assert _row(rig, name)["read_count"] == 0
