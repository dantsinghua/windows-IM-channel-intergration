from __future__ import annotations
import logging
from typing import Any, Awaitable, Callable, Optional

from ..api.auth import ApiError

log = logging.getLogger("qtrade.accounts")

LoginFn = Callable[[dict[str, Any], Optional[str], Optional[str]], Awaitable[Optional[str]]]   # (row, account, secret) -> 'running'|'login_required'|None(未接)
PrepareLoginFn = Callable[[dict[str, Any]], Awaitable[Optional[bool]]]
LoginProbeFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]

STOPPABLE = ("provisioning", "starting", "login_required", "logging_in", "running", "degraded", "error")
STARTABLE = ("created", "stopped", "error")
LOGIN_PHASE = ("login_required", "logging_in")
LOGIN_MODES = ("password", "qrcode", "manual")
OFFLINE_CODES = ("KICKED", "LOGGED_OUT", "TOKEN_EXPIRED", "LOGIN_TIMEOUT")        # 05 §2.5.4 掉线原因组(伴随 login_required)
STATE_CACHE_MS = 2000
BATCH_ACTIONS = ("start", "stop", "restart", "enable", "disable")
SETTINGS_KEYS = ("send", "sessions", "gates", "auto_recover", "capture_text", "retention_days", "mail_route_id", "auto_stop_on_pressure")   # #22 / 05 §2.5.5

async def _login_not_wired(row: dict[str, Any], account: Optional[str], secret: Optional[str]) -> Optional[str]:
    return None

def _invalid(message, reason, pointer):
    return ApiError(400, "INVALID_ARGS", message, reason=reason, extra={"details": [{"pointer": pointer}]})

def _capture_settings(body, cols):
    if "capture_text" in body:
        v = body["capture_text"]
        if v is not None and not isinstance(v, bool):
            raise _invalid("capture_text 须为 bool 或 null", "bad_capture_text", "/capture_text")
        cols["capture_text"] = None if v is None else int(v)
    if "retention_days" in body:
        v = body["retention_days"]
        if v is not None and (not isinstance(v, int) or v <= 0 or v > 30):
            raise _invalid("retention_days 须在 1..30(E-18)", "retention_too_long", "/retention_days")
        cols["retention_days"] = v
