"""B1/M2小批独验：R6-120 §9、02独立数据期限、B1 §3的claim/UNKNOWN。

复用独立真实App夹具；仅外部Disk/SMTP是假。旧inflight门调用materialize，
本文件刻意调用真实Maintenance.cleanup_once/check_watermark，不改产品状态机。
"""
from __future__ import annotations

import json
import shutil
from dataclasses import replace

import pytest

from test_spec_delivery_obligations_20261102 import forbid_real_connect, rig_factory
from qtrade_agent.maintenance import FakeDisk

DAY = 86400_000


@pytest.fixture(autouse=True)
def small_isolated_budget(tmp_path):
    assert shutil.disk_usage("/mnt/d").free > 62 * 1024**3, "D volume reserve: stop new writes"
    import relay.qtrade_native_port as port
    import tomllib
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    project = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    declared = project["tool"]["uv"]["sources"]["xunjia-collector-runtime"]["path"]
    wheel = (repo / declared).resolve()
    assert wheel.parent == (repo / "vendor").resolve() and wheel.suffix == ".whl" and wheel.is_file()
    assert Path(port.__file__).resolve() == wheel / "relay" / "qtrade_native_port.py", "runtime must load from the declared vendor wheel"
    yield
    root = tmp_path
    used = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    assert used <= int(0.1 * 1024**3), "B1 isolated test budget exceeded"


async def test_critical_cap_survives_normal_and_expires_old_source_with_new_outbox(rig_factory):
    r = rig_factory()
    t0 = r.clock()
    await r.receive(text="B1 boundary old source")
    original = r.obligations()[0]
    assert original["source_ts_ms"] == t0 and original["expires_ms"] == t0 + 30 * DAY
    r.clock.set_ms(t0 + 9 * DAY)
    assert r.app.mail.materialize_once(now_ms=r.clock()) == 1
    queued = r.rows("mail_outbox")[0]
    assert queued["created_ms"] == t0 + 9 * DAY and queued["status"] == "QUEUED"

    r.clock.set_ms(t0 + 10 * DAY)
    disk = FakeDisk(free=0)  # 外部余量持续不足，真实水位策略完成30→14→7。
    r.app.maintenance.disk = disk
    pressure = r.app.maintenance.check_watermark(now_ms=r.clock())
    assert pressure["level"] == "critical" and r.store.retention_critical_cap == 7
    assert not r.rows("messages", "id=?", (original["local_message_id"],))
    survivor = r.app.mail.ms.outbox_get(queued["id"])
    assert survivor is not None, "created_ms为t9的行不能被当成t0旧邮件删行"
    assert survivor["created_ms"] == queued["created_ms"]
    disk.free = 100_000
    recovered = r.app.maintenance.check_watermark(now_ms=r.clock())
    assert recovered["level"] == "normal" and r.store.retention_critical_cap == 7

    await r.send()
    after = r.rows("mail_delivery_obligation", "id=?", (original["id"],))[0]
    outbox = r.app.mail.ms.outbox_get(queued["id"])
    print("CRITICAL_SOURCE_BOUNDARY", {"source": t0, "created": queued["created_ms"],
        "now": r.clock(), "cap": r.store.retention_critical_cap, "message_exists": False,
        "sent_count": len(r.smtp.sent), "obligation_state": after["state"],
        "outbox_state": outbox["status"] if outbox else None,
        "deadline": after["expires_ms"], "body_present": bool(outbox and outbox["body_text"])})
    assert not r.smtp.sent, "真实critical已收紧7天并恢复normal，不能发送t0的已过期义务"
    assert after["state"] == "EXPIRED" and after["expires_ms"] <= t0 + 7 * DAY
    assert json.loads(after["facts_json"]) == {} and json.loads(after["media_json"]) == []
    assert outbox is not None and outbox["status"] == "DISCARDED" and outbox["body_text"] == ""
    assert outbox["rfc_message_id"] == queued["rfc_message_id"]


async def test_actual_maintenance_keeps_sending_row_until_smtp_returns(rig_factory):
    r = rig_factory()
    t0 = r.clock()
    r.store.patch_account("wx01", retention_days=7)
    # 既有mail行使用自己的数据类期限；不靠message override暗改此期限。
    r.app.maintenance.cfg = replace(r.app.maintenance.cfg, mail_inbox_rows_days=7)
    await r.receive(text="B1 boundary inflight body")
    assert r.app.mail.materialize_once(now_ms=r.clock()) == 1
    obligation = r.obligations()[0]
    queued = r.rows("mail_outbox")[0]
    saved_send = r.smtp.send
    during = []

    def smtp_with_real_cleanup(*args):
        before = r.app.mail.ms.outbox_get(queued["id"])
        assert before["status"] == "SENDING" and before["rfc_message_id"] == queued["rfc_message_id"]
        assert not r.store.con.in_transaction
        r.clock.set_ms(t0 + 8 * DAY)
        cleanup = r.app.maintenance.cleanup_once(now_ms=r.clock())
        mail = r.app.mail.ms.outbox_get(queued["id"])
        owner = r.rows("mail_delivery_obligation", "id=?", (obligation["id"],))
        during.append({"mail": mail, "owner": owner, "deleted_outbox": cleanup.deleted.get("mail_outbox", 0)})
        return saved_send(*args)  # 让真正Sender按假SMTP的250事实继续结算，非断言中断发送。

    r.smtp.send = smtp_with_real_cleanup
    await r.send()
    r.smtp.send = saved_send
    after = r.app.mail.ms.outbox_get(queued["id"])
    print("MAINTENANCE_INFLIGHT", {"during_row_exists": bool(during[0]["mail"]),
        "during_owner_exists": bool(during[0]["owner"]), "deleted_outbox": during[0]["deleted_outbox"],
        "smtp_calls": len(r.smtp.sent), "after_state": after["status"] if after else None})
    assert during[0]["mail"] is not None, "真实Maintenance在SMTP未返回时删掉了SENDING行"
    assert during[0]["mail"]["status"] == "SENDING" and during[0]["mail"]["body_text"]
    assert during[0]["mail"]["rfc_message_id"] == queued["rfc_message_id"]
    assert during[0]["owner"][0]["notice_key"] == obligation["notice_key"]
    assert during[0]["owner"][0]["outbox_id"] == queued["id"]
    assert after is not None and after["status"] == "SENT" and after["smtp_response"] == "250 OK"
    assert after["rfc_message_id"] == queued["rfc_message_id"] and after["body_text"] == ""
    assert r.obligations()[0]["state"] == "EXPIRED"
    await r.send()
    assert len(r.smtp.sent) == 1 and len(r.rows("mail_outbox")) == 1


async def test_missing_local_projection_alone_does_not_expire_valid_obligation(rig_factory):
    """负向控制：修复不得把local message缺失当作期限判断。"""
    r = rig_factory()
    await r.receive(text="B1 valid without projection")
    original = r.obligations()[0]
    r.store.con.execute("DELETE FROM messages WHERE id=?", (original["local_message_id"],))
    r.clock.advance(DAY)
    r.app.maintenance.cleanup_once(now_ms=r.clock())
    await r.send()
    assert len(r.smtp.sent) == 1
    after = r.obligations()[0]
    assert after["notice_key"] == original["notice_key"] and after["expires_ms"] == original["expires_ms"]
    assert r.app.mail.ms.outbox_get(after["outbox_id"])["status"] == "SENT"


async def test_reopen_unknown_keeps_original_identity_and_never_resends(rig_factory, tmp_path):
    """有效证据期内真实App重开，SENDING只恢复DEAD/UNKNOWN，正常清理不抹结果。"""
    db = tmp_path / "unknown-mail.db"
    first = rig_factory(db_path=db)
    await first.receive(text="B1 unknown evidence")
    assert first.app.mail.materialize_once(now_ms=first.clock()) == 1
    queued = first.rows("mail_outbox")[0]
    obligation = first.obligations()[0]

    class SimulatedPowerLoss(BaseException):
        pass

    def interrupted(*args):
        assert first.app.mail.ms.outbox_get(queued["id"])["status"] == "SENDING"
        raise SimulatedPowerLoss()

    first.smtp.send = interrupted
    with pytest.raises(SimulatedPowerLoss):
        await first.send()
    first.store.close()
    reopened = rig_factory(db_path=db)
    reopened.clock.advance(DAY)
    reopened.app.maintenance.cleanup_once(now_ms=reopened.clock())
    await reopened.send()
    after = reopened.app.mail.ms.outbox_get(queued["id"])
    assert after["status"] == "DEAD" and after["last_error"] == "smtp_outcome_unknown"
    assert after["id"] == queued["id"] and after["rfc_message_id"] == queued["rfc_message_id"]
    owner = reopened.obligations()[0]
    assert owner["notice_key"] == obligation["notice_key"] and owner["outbox_id"] == queued["id"]
    assert not first.smtp.sent and not reopened.smtp.sent and len(reopened.rows("mail_outbox")) == 1
