"""Process-local trust for new commands and a durable, scoped replay marker."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json

PREFIX = "xunjia-v22-qidian-private/1/"
# The Bus's compact idempotency hash outlives its ordinary command audit.
RETAIN_KEY = 253370764800000  # 9999-01-01 UTC, also representable by API date formatters.
_executing = ContextVar("qidian_private_claim", default=None)
_issuer = object()


def actor_for(command, account_id, epoch):
    # Sender state and carrier timestamps may change on a read-only query.
    identity = {k: v for k, v in command.items() if k not in ("status", "created_at")}
    material = json.dumps([account_id, epoch, identity], sort_keys=True, ensure_ascii=False,
                          separators=(",", ":")).encode()
    return PREFIX + sha256(material).hexdigest()


def issue(cmd, actor):
    cmd.origin.actor = actor
    cmd._qidian_claim = (_issuer, actor)


def trusted(cmd):
    return getattr(cmd, "_qidian_claim", None) == (_issuer, cmd.origin.actor)


@contextmanager
def executing(cmd):
    token = _executing.set(cmd if trusted(cmd) else None)
    try:
        yield
    finally:
        _executing.reset(token)


def current():
    return _executing.get()
