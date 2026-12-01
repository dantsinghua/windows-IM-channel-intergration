"""F-01a 纵深防御:``WinFirewall`` 生成的 PowerShell 里,任何插值字段都只能是**一个**字面量(2026-11-30 整改 T2)。

即使入口校验漏了,``name`` / ``program`` / ``interface_alias`` / ``remote_address`` 含单引号(含 PowerShell 同样认作
单引号的 U+2018~U+201B)、反引号、换行、``$()``、双引号时,也不得有任何字符落到字面量之外被求值。

做法:替换 ``run_text`` / ``subprocess.run``,只**捕获**入参,绝不起真实进程(``Popen``、``os.system``、
``asyncio.create_subprocess_*`` 一并封死);再按 PowerShell 单引号字符串规则把脚本反解析成「代码区」与「字面量」:
- 载荷标记 ``PWNED`` 不得出现在代码区(双引号串、注释、here-string ``@"…"@`` 都按代码区保守处理);
- 正常返回时,原值须**原样**作为某个单引号字面量、或经 stdin JSON 的某个字符串送达(``-EncodedCommand`` 会先解码);
- 实现也可以在起进程前直接拒绝(抛异常),此时只要求载荷没进任何代码区。

规格依据:04 §2.6.3 L388-399(规则字段与幂等语义,``WinFirewall`` 是唯一拥有者);02 §3.6 #17 L1972 / #45 L2002;
F-01 修复方向见 docs/reviews/2026-11-30-full-code-review.md L283-284。
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import os
import subprocess
from dataclasses import dataclass
from typing import Any, Optional

import pytest

from qtrade_winagent.backends import FirewallRuleSpec

SVC_EXE = "C:\\ProgramData\\QTrade\\winagent\\qtrade-winagent-svc.exe"
MARKER = "PWNED"

# PowerShell 把这五个都当单引号(tokenizer 的 IsSingleQuote),四个都当双引号
SQ = "'\u2018\u2019\u201a\u201b"
DQ = '"\u201c\u201d\u201e'


# ====================================================================== PowerShell 单引号规则反解析
def split_powershell(script: str) -> tuple[str, list[str]]:
    """把脚本切成 ``(代码区文本, [单引号字面量的反解值…])``。

    - ``'…'``:内部连续两个单引号类字符 = 一个字面单引号;反引号在单引号串里**不**转义。
    - ``@'<换行>…<换行>'@``:单引号 here-string,内容原样为字面量。
    - ``"…"`` / ``@"…"@`` / ``#…`` / ``<#…#>`` / 反引号转义:全部计入代码区(双引号会展开 ``$()``,保守)。
    """
    code: list[str] = []
    lits: list[str] = []
    i, n = 0, len(script)
    while i < n:
        ch = script[i]
        if ch == "`":
            code.append(script[i:i + 2])
            i += 2
            continue
        if ch == "<" and script.startswith("<#", i):
            j = script.find("#>", i + 2)
            j = n if j < 0 else j + 2
            code.append(script[i:j])
            i = j
            continue
        if ch == "#":
            j = script.find("\n", i)
            j = n if j < 0 else j
            code.append(script[i:j])
            i = j
            continue
        if ch == "@" and i + 1 < n and script[i + 1] in SQ + DQ:
            k = i + 2
            while k < n and script[k] in " \t":
                k += 1
            nl = k if script[k:k + 1] == "\n" else (k + 1 if script[k:k + 2] == "\r\n" else -1)
            if nl >= 0:
                quotes = SQ if script[i + 1] in SQ else DQ
                p, end = nl, -1
                while p < n:
                    if script[p] == "\n" and p + 2 < n + 1 and script[p + 1:p + 2] and script[p + 1] in quotes \
                            and script[p + 2:p + 3] == "@":
                        end = p
                        break
                    p += 1
                body = script[nl + 1:end if end >= 0 else n]
                if body.endswith("\r"):
                    body = body[:-1]
                (lits if quotes is SQ else code).append(body)
                i = n if end < 0 else end + 3
                continue
        if ch in SQ:
            j, buf = i + 1, []
            while j < n:
                c = script[j]
                if c in SQ:
                    if j + 1 < n and script[j + 1] in SQ:
                        buf.append(script[j + 1])
                        j += 2
                        continue
                    break
                buf.append(c)
                j += 1
            lits.append("".join(buf))
            i = j + 1
            continue
        if ch in DQ:
            j, buf = i + 1, [ch]
            while j < n:
                c = script[j]
                if c == "`":
                    buf.append(script[j:j + 2])
                    j += 2
                    continue
                if c in DQ:
                    if j + 1 < n and script[j + 1] in DQ:
                        buf.append(script[j:j + 2])
                        j += 2
                        continue
                    buf.append(c)
                    j += 1
                    break
                buf.append(c)
                j += 1
            code.append("".join(buf))
            i = j
            continue
        code.append(ch)
        i += 1
    return "".join(code), lits


def test_split_powershell_self_check():
    """反解析器自检:与 PowerShell 单引号规则一致(含当前缺陷的形状)。"""
    code, lits = split_powershell("-RemoteAddress '10.0.0.0/8'; Write-Output PWNED; '' -Profile Any")
    assert MARKER in code and lits == ["10.0.0.0/8", ""]
    code, lits = split_powershell("-RemoteAddress '10.0.0.0/8''; Write-Output PWNED; ''' -Profile Any")
    assert MARKER not in code and lits == ["10.0.0.0/8'; Write-Output PWNED; '"]
    code, lits = split_powershell("-X 'a\u2019\u2019b' -Y \"$(Write-Output PWNED)\"")
    assert lits == ["a\u2019b"] and MARKER in code
    code, lits = split_powershell("$v = @'\nx'; Write-Output PWNED\n'@\nUse $v # don't")
    assert lits == ["x'; Write-Output PWNED"] and MARKER not in code
    code, lits = split_powershell("-X 'a`'; Write-Output PWNED; ''")
    assert MARKER in code


# ====================================================================== 捕获进程调用(绝不真执行)
@dataclass
class Call:
    argv: list[str]
    stdin: Optional[str]
    shell: bool = False


def _stdin_text(data: Any) -> Optional[str]:
    if data is None:
        return None
    if isinstance(data, bytes):
        for enc in ("utf-8", "utf-16-le"):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
        return data.decode("latin-1")
    return str(data)


class Recorder:
    def __init__(self) -> None:
        self.calls: list[Call] = []

    def run_text(self, args, *a, **kw):                      # noqa: ANN001 —— 与 win.run_text 同形
        self.calls.append(Call([str(x) for x in args], _stdin_text(kw.get("input"))))
        return subprocess.CompletedProcess(list(args), 1, "", "")

    def subprocess_run(self, args, *a, **kw):                # noqa: ANN001 —— 与 subprocess.run 同形
        if isinstance(args, (str, bytes)):
            self.calls.append(Call([_stdin_text(args) or ""], _stdin_text(kw.get("input")), shell=True))
        else:
            self.calls.append(Call([str(x) for x in args], _stdin_text(kw.get("input"))))
        texty = kw.get("text") or kw.get("universal_newlines") or kw.get("encoding")
        empty: Any = "" if texty else b""
        return subprocess.CompletedProcess(args, 1, empty, empty)


def _forbid(*_a, **_kw):
    raise AssertionError("测试禁止起真实进程:只允许经 run_text / subprocess.run 被捕获")


async def _forbid_async(*_a, **_kw):
    raise AssertionError("测试禁止起真实进程(asyncio subprocess)")


@pytest.fixture
def recorder(monkeypatch) -> Recorder:
    import qtrade_winagent.win as win_pkg
    import qtrade_winagent.win.firewall as fwmod

    rec = Recorder()
    monkeypatch.setattr(win_pkg, "run_text", rec.run_text)
    for mod in (fwmod,):
        if hasattr(mod, "run_text"):
            monkeypatch.setattr(mod, "run_text", rec.run_text)
        if hasattr(mod, "subprocess"):
            monkeypatch.setattr(mod.subprocess, "run", rec.subprocess_run)
    monkeypatch.setattr(subprocess, "run", rec.subprocess_run)
    monkeypatch.setattr(subprocess, "Popen", _forbid)
    monkeypatch.setattr(subprocess, "call", _forbid)
    monkeypatch.setattr(subprocess, "check_call", _forbid)
    monkeypatch.setattr(subprocess, "check_output", _forbid)
    monkeypatch.setattr(os, "system", _forbid)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbid_async)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", _forbid_async)
    for mod in (win_pkg, fwmod):
        if hasattr(mod, "require_windows"):
            monkeypatch.setattr(mod, "require_windows", lambda *_a, **_k: None)
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    return rec


# ====================================================================== 判定
def _flag_matches(arg: str, full: str) -> bool:
    a = arg.lower()
    return len(a) >= 2 and a.startswith("-") and full.startswith(a)


def channels(call: Call) -> tuple[list[str], list[str]]:
    """一个调用 → ``([会被当代码解释的脚本…], [纯数据字符串…])``。"""
    if call.shell:
        return [call.argv[0]], []
    argv = call.argv
    exe = os.path.basename(argv[0].replace("\\", "/")).lower() if argv else ""
    data: list[str] = []
    scripts: list[str] = []
    stdin_is_script = False
    if "powershell" in exe or "pwsh" in exe:
        for idx, arg in enumerate(argv[1:], start=1):
            if _flag_matches(arg, "-encodedcommand") and idx + 1 < len(argv):
                scripts.append(base64.b64decode(argv[idx + 1]).decode("utf-16-le"))
                break
            if _flag_matches(arg, "-command"):
                rest = argv[idx + 1:]
                if rest == ["-"]:
                    stdin_is_script = True
                else:
                    scripts.append(" ".join(rest))
                break
        else:
            scripts.append(" ".join(argv[1:]))
    else:
        for arg in argv[1:]:
            data.append(arg)
            if "=" in arg:
                data.append(arg.split("=", 1)[1])
    if call.stdin is not None:
        if stdin_is_script:
            scripts.append(call.stdin)
        else:
            data.extend(_json_strings(call.stdin))
    return scripts, data


def _json_strings(text: str) -> list[str]:
    try:
        obj = json.loads(text)
    except ValueError:
        return [text]
    out: list[str] = []

    def walk(o: Any) -> None:
        if isinstance(o, str):
            out.append(o)
        elif isinstance(o, dict):
            for k, v in o.items():
                out.append(str(k))
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out


def assert_only_literal(calls: list[Call], value: str, *, raised: Optional[BaseException]) -> None:
    delivered = False
    for call in calls:
        scripts, data = channels(call)
        for script in scripts:
            code, lits = split_powershell(script)
            assert MARKER not in code, (
                f"载荷落在字面量之外,会被 LocalSystem 的 PowerShell 求值:\n{script}")
            delivered = delivered or value in lits
        delivered = delivered or value in data
    if raised is None:
        assert delivered, (f"值没有被原样作为单一字面量 / stdin 数据送达(被截断、改写或拆开):{value!r}\n"
                           + "\n".join(repr(c) for c in calls))


# ====================================================================== 用例
HOSTILE = [
    pytest.param("x'; Write-Output PWNED; '", id="single-quote"),
    pytest.param("x\u2019; Write-Output PWNED; \u2018", id="smart-quote"),
    pytest.param("x`'; Write-Output PWNED; '", id="backtick-then-quote"),
    pytest.param("x\n'@\nWrite-Output PWNED\n@'", id="here-string-terminator"),
    pytest.param("C:\\Users\\O'Brien\\qtrade-winagent-svc.exe", id="benign-apostrophe-path"),
    pytest.param("x$(Write-Output PWNED)", id="dollar-subexpression"),
    pytest.param("x\nWrite-Output PWNED", id="newline"),
    pytest.param('x"; Write-Output PWNED; "', id="double-quote"),
]
FIELDS = ["name", "program", "interface_alias", "remote_address"]


def _base() -> FirewallRuleSpec:
    return FirewallRuleSpec(name="QTrade-Agent-17600-LAN", program=SVC_EXE, local_port=17600,
                            interface_alias="vEthernet (WSL)", remote_address="192.168.3.0/24")


def _run(fn, *args):
    try:
        fn(*args)
    except AssertionError:
        raise
    except Exception as e:                                   # noqa: BLE001 —— 起进程前拒绝也算安全
        return e
    return None


@pytest.mark.parametrize("path", ["create", "update"])
@pytest.mark.parametrize("value", HOSTILE)
@pytest.mark.parametrize("field", FIELDS)
def test_put_rule_interpolates_each_field_as_one_literal(recorder, monkeypatch, field, value, path):
    from qtrade_winagent.win.firewall import WinFirewall

    spec = dataclasses.replace(_base(), **{field: value})
    existing = None if path == "create" else dataclasses.replace(spec, local_port=17601)   # 任一项不同 ⇒ Set 路径
    fw = WinFirewall()
    monkeypatch.setattr(fw, "get_rule", lambda _name: existing)
    raised = _run(fw.put_rule, spec)
    assert_only_literal(recorder.calls, value, raised=raised)


@pytest.mark.parametrize("value", HOSTILE)
def test_get_rule_interpolates_name_as_one_literal(recorder, value):
    from qtrade_winagent.win.firewall import WinFirewall

    raised = _run(WinFirewall().get_rule, value)
    assert_only_literal(recorder.calls, value, raised=raised)


@pytest.mark.parametrize("value", HOSTILE)
def test_delete_rule_interpolates_name_as_one_literal(recorder, monkeypatch, value):
    from qtrade_winagent.win.firewall import WinFirewall

    fw = WinFirewall()
    monkeypatch.setattr(fw, "get_rule", lambda name: dataclasses.replace(_base(), name=name))
    raised = _run(fw.delete_rule, value)
    assert_only_literal(recorder.calls, value, raised=raised)


@pytest.mark.parametrize("path", ["create", "update"])
def test_benign_fields_are_delivered_verbatim(recorder, monkeypatch, path):
    """合法值行为不变:四个字段都原样送达(04 §2.6.3 L390-395 表里的那几项)。"""
    from qtrade_winagent.win.firewall import WinFirewall

    spec = FirewallRuleSpec(name="QTrade-WinAgent-17610-from-WSL", program=SVC_EXE, local_port=17610,
                            interface_alias="vEthernet (WSL (Hyper-V firewall))", remote_address="172.23.16.0/20")
    existing = None if path == "create" else dataclasses.replace(spec, remote_address="172.28.0.0/20")
    fw = WinFirewall()
    monkeypatch.setattr(fw, "get_rule", lambda _name: existing)
    assert _run(fw.put_rule, spec) is None
    for field in FIELDS:
        assert_only_literal(recorder.calls, getattr(spec, field), raised=None)
