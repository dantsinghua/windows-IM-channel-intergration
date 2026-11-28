"""Bootstrap diagnostics safe before logging, configuration, or Vault is ready."""
from __future__ import annotations
import json
import os
import sqlite3
import sys
import time
import tomllib
from pathlib import Path
import logging
import ntpath
import re
from typing import Any, Optional
from .logfmt import WaFormatter, get_logger


def startup_diagnostic(error: BaseException, stage: str) -> dict:
    code = getattr(error, "winerror", None) or getattr(error, "errno", 0) or 0
    reason = {5: "ACCESS_DENIED", 13: "ACCESS_DENIED", 126: "NATIVE_DEPENDENCY_MISSING",
              193: "EXECUTABLE_ARCHITECTURE_INVALID", 577: "EXECUTABLE_SIGNATURE_REJECTED",
              10048: "PORT_IN_USE", 98: "PORT_IN_USE", 1260: "EXECUTION_POLICY_BLOCKED"}.get(code, "STARTUP_EXCEPTION")
    if isinstance(error, (tomllib.TOMLDecodeError, UnicodeError)):
        reason = "CONFIG_INVALID"
    elif isinstance(error, FileNotFoundError):
        reason = "CONFIG_MISSING" if stage == "configuration" else "DEPENDENCY_FILE_MISSING"
    elif isinstance(error, PermissionError):
        reason = "ACCESS_DENIED"
    elif isinstance(error, TimeoutError):
        reason = "STARTUP_TIMEOUT"
    elif isinstance(error, sqlite3.Error):
        reason = getattr(error, "sqlite_errorname", None) or "DATABASE_STARTUP_FAILED"
    return {"success": False, "time": time.time(), "pid": os.getpid(), "stage": stage,
            "reason": reason, "native_code": code, "error_type": type(error).__name__}

def record_startup_failure(root: str, report: dict) -> None:
    text = json.dumps(report, ensure_ascii=True)
    if sys.stderr is not None:
        try:
            sys.stderr.write(text + "\n")
            sys.stderr.flush()
        except OSError:
            pass
    try:
        base = Path(root)
        if not base.is_dir() or base.is_symlink():
            return
        directory = base / "logs"
        if directory.is_symlink():
            return
        directory.mkdir(exist_ok=True)
        temporary = directory / ("startup-failure." + str(os.getpid()) + ".tmp")
        temporary.write_text(text + "\n", encoding="utf-8")
        temporary.replace(directory / "startup-failure.json")
    except OSError:
        # The service manager still gets a nonzero initialization result.
        pass


log = get_logger("svc")
DEFAULT_ROOT = os.path.expandvars(r"%ProgramData%\QTrade\winagent")


def setup_logging(level: str, log_dir: Optional[str]) -> None:
    """**禁止任何模块自己 basicConfig**(02 §2.9);全进程只在这里配一次,按天滚动留 30 天。"""
    return configure_logging(level, log_dir, WaFormatter)


def configure_logging(level: str, log_dir: Optional[str], formatter) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    h: logging.Handler = logging.StreamHandler(sys.stderr)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        from logging.handlers import TimedRotatingFileHandler
        h = TimedRotatingFileHandler(os.path.join(log_dir, "winagent.log"), when="midnight", backupCount=30,
                                     encoding="utf-8")
    h.setFormatter(formatter())
    root.addHandler(h)


def contain(path: str, root: str) -> str:
    """**自包含重基**:把配置里的一条**写入**路径钉进 ``root``,不看平台、不看变量展不展得开。

    ``--dev``/假后端装配走这条(README §3:「只起 HTTP + 假后端,**不动任何真系统状态**」)。
    🔴 它**不能**靠 ``expand()`` 的「展不开才兜底」——那只是 Linux 上的巧合:真 Windows 上
    ``%ProgramData%`` 展得开,vault / 内核落盘 / ``.wslconfig`` 备份会一起逃出 ``--root``
    落进生产目录 ``C:\\ProgramData\\QTrade\\``(实测:跑一次 pytest 就在生产熵文件的位置上
    留下一把 ``FakeCrypto`` 造的假熵)。所以这里是**显式开关**,与能否展开无关。

    取法:先 ``expandvars``,取 ``QTrade`` 段之后的相对段(没有 ``QTrade`` 段则取末段);
    仍带 ``%`` 的段与 ``.``/``..`` 一律丢弃,保证结果**绝对**且**无未展开变量**。
    """
    segs = [s for s in os.path.expandvars(path).replace("\\", "/").split("/") if s]
    segs = segs[segs.index("QTrade") + 1:] if "QTrade" in segs else segs[-1:]
    return os.path.abspath(os.path.join(root, *[s for s in segs if "%" not in s and s not in (".", "..")]))


def expand(path: str, root: str) -> str:
    """Resolve shipped QTrade defaults from the real winagent install root.

    Explicit custom paths retain their meaning. Development writes use
    contain() instead, so they cannot escape the supplied isolated root.
    """
    return expand_path(path, root, contain)


def expand_path(path: str, root: str, fallback) -> str:
    prefix = "%programdata%/qtrade"
    normalized = path.replace("\\", "/")
    if normalized.lower() == prefix or normalized.lower().startswith(prefix + "/"):
        # Root names the real winagent directory, even on a relocated install.
        # Only rebase our shipped defaults, never arbitrary absolute settings.
        pathmod = ntpath if ntpath.isabs(root) and "\\" in root else os.path
        product_root = pathmod.dirname(pathmod.normpath(root))
        relative = [part for part in normalized[len(prefix):].split("/") if part]
        if relative and relative[0].lower() == "winagent":
            return pathmod.join(root, *relative[1:])
        return pathmod.join(product_root, *relative)
    p = os.path.expandvars(path)
    return fallback(p, root) if "%" in p else p


def read_toml(path: str) -> dict[str, Any]:
    """读 ``winagent.toml``;不存在 ⇒ 空(全默认)。**容忍 UTF-8 BOM**:Windows 记事本 / PowerShell 5.1 ``Set-Content``
    写出的文件常带 BOM,``tomllib.load`` 遇 BOM 直接 ``Invalid statement (line 1)`` ⇒ 服务起不来。"""
    import tomllib
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}
    return tomllib.loads(raw.decode("utf-8-sig"))


def validate_install_sid(value: str) -> bool:
    if not isinstance(value, str) or not re.fullmatch(
            r"S-1-(?:5-21|12-1)-[0-9]+-[0-9]+-[0-9]+-[0-9]+", value):
        return False
    if any(int(part) > 0xFFFFFFFF for part in value.split("-")[4:]):
        return False
    if sys.platform == "win32":
        try:
            import win32security
            sid = win32security.ConvertStringSidToSid(value)
            return win32security.ConvertSidToStringSid(sid) == value
        except Exception:
            return False
    return True
