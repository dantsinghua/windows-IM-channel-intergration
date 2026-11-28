"""W1 ownership must also cover boot/self-heal with no login wizard session."""
import json

import pytest

from tests.acceptance.test_spec_cleanup_tickets_20261102 import (
    LEDGER, OWNER, ticket_stack,
)


def prepare(stack, monkeypatch):
    target = {**OWNER, "pid": 6304, "exe": "c:\\isolated\\chatlog.exe", "mode": "server",
              "resource_id": "selfheal-resource", "work_dir": "c:\\isolated\\chatlog-work",
              "sha256": "a" * 64}
    backend = stack.backend
    backend.data_key = backend.img_key = True
    backend.wxid = "synthetic-wxid"
    backend.logged_in = True
    monkeypatch.setattr(backend, "chatlog_stop_target", lambda: dict(target) if backend.chatlog_pid else None,
                        raising=False)

    async def serve():
        backend.calls.append("chatlog_serve")
        backend.chatlog_pid = target["pid"]
        backend.chatlog_mode = "server"
        stack.native.processes[target["pid"]] = dict(target)
        return target["pid"]

    monkeypatch.setattr(backend, "chatlog_serve", serve)
    original_stop = backend.chatlog_stop

    async def stop():
        await original_stop()
        stack.native.processes.pop(target["pid"], None)
        stack.native.exited.add(target["pid"])

    monkeypatch.setattr(backend, "chatlog_stop", stop)
    return target


async def test_selfheal_without_login_session_registers_owned_resource(ticket_stack, monkeypatch):
    stack = ticket_stack
    target = prepare(stack, monkeypatch)
    assert stack.user.wechat.session is None
    assert await stack.user.wechat.ensure_server() is True
    assert stack.user.wechat.session is None, "self-heal must not create a login wizard session"
    ledger = stack.db.get_setting(LEDGER)
    assert ledger is not None, "boot/self-heal acquired a process without durable cleanup ownership"
    serialized = json.dumps(ledger)
    assert target["resource_id"] in serialized and "chatlog-server" in serialized
    assert stack.native.terminated == []


async def test_selfheal_exit_failure_cannot_report_clean_and_drop_link(ticket_stack, monkeypatch):
    stack = ticket_stack
    target = prepare(stack, monkeypatch)
    assert await stack.user.wechat.ensure_server() is True

    async def failed_stop():
        raise PermissionError("synthetic local stop denied")

    original = stack.backend.chatlog_stop
    monkeypatch.setattr(stack.backend, "chatlog_stop", failed_stop)
    stack.native.exit_on_terminate = False
    try:
        outcome = await stack.user.stop()
        assert outcome["cleanup_pending"] is True, "failed self-heal cleanup was reported complete"
        if stack.pipe.closes:
            assert outcome["handoff_acked"] is True
            assert target["resource_id"] in json.dumps(stack.db.get_setting(LEDGER))
        else:
            assert outcome["handoff_acked"] is False
    finally:
        monkeypatch.setattr(stack.backend, "chatlog_stop", original)


@pytest.mark.parametrize("boundary", ["legacy-peer", "lost-ack"])
async def test_selfheal_failed_cleanup_without_handoff_ack_keeps_link(ticket_stack, monkeypatch, boundary):
    stack = ticket_stack
    prepare(stack, monkeypatch)
    original_control = stack.user.link.control_call
    original_capabilities = list(stack.user.link.welcome.get("capabilities", []))
    if boundary == "legacy-peer":
        stack.user.link.welcome["capabilities"] = []
    assert await stack.user.wechat.ensure_server() is True
    assert stack.user.wechat.session is None

    async def failed_stop():
        raise PermissionError("synthetic local stop denied")

    async def unavailable_control(method, params, **kwargs):
        if method in ("wechat.cleanup.handoff", "wechat.cleanup.cancel"):
            raise ConnectionError("synthetic no durable handoff ACK")
        return await original_control(method, params, **kwargs)

    original_stop = stack.backend.chatlog_stop
    monkeypatch.setattr(stack.backend, "chatlog_stop", failed_stop)
    if boundary == "lost-ack":
        monkeypatch.setattr(stack.user.link, "control_call", unavailable_control)
    before_closes = len(stack.pipe.closes)
    try:
        outcome = await stack.user.stop()
        assert outcome == {"cleanup_pending": True, "handoff_acked": False}
        assert len(stack.pipe.closes) == before_closes
        assert stack.user.wechat.cleanup_status()["cleanup_pending"] is True
    finally:
        monkeypatch.setattr(stack.backend, "chatlog_stop", original_stop)
        monkeypatch.setattr(stack.user.link, "control_call", original_control)
        stack.user.link.welcome["capabilities"] = original_capabilities
