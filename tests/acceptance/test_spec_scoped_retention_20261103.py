"""02 2.8.4 scoped override plus critical cap; real Store/FTS/Maintenance.

Expected days are literal contract cases, not a replacement retention resolver.
Only disk pressure is synthetic. All messages/native sources are real tmp data.
"""
import json
from types import SimpleNamespace

import pytest

from qtrade_agent.maintenance import BackupConfig, FakeDisk, MaintenanceService, RetentionConfig
from qtrade_agent.models import Message, Session
from qtrade_agent.store import Store


NOW_MS = 1800000000000
DAY_MS = 86400000
OFFSETS = (-1, 0, 1)
EXPIRED = (True, False, False)  # Existing contract: older than cutoff, strict <.


@pytest.fixture
def local(tmp_path):
    now = [NOW_MS]
    store = Store(str(tmp_path / "agent.sqlite3"), clock=lambda: now[0]).open()
    store.ensure_account("wx96", "wechat", state="running", self_uid="synthetic-scoped-uid")
    yield SimpleNamespace(store=store, now=now, root=tmp_path)
    store.close()


def service(local, global_days, *, disk=None):
    return MaintenanceService(local.store, cfg=RetentionConfig(messages_days=global_days),
        data_dir=str(local.root), disk=disk or FakeDisk(free=100000), clock=lambda: local.now[0],
        backup=BackupConfig(backup_dir=str(local.root / "backup")))


def seed_boundaries(local, days, account_days, session_days, *, phase):
    store = local.store
    store.patch_account("wx96", retention_days=account_days)
    samples = []
    for i, offset in enumerate(OFFSETS):
        token = f"scoped{phase}boundary{i}marker"
        stamp = local.now[0] - days * DAY_MS + offset
        msg = Message(account_id="wx96", channel="wechat",
            session=Session("wx96", "synthetic-peer", "private"), dir="in", type="text",
            text=token, ts_ms=stamp, source="chatlog", ext_msg_id=f"{phase}-native-{i}")
        result = store.ingest(msg, now_ms=local.now[0])
        row = store.con.execute("SELECT seq,payload_json,created_ms FROM native_capture_source WHERE message_id=?",
                                (result.id,)).fetchone()
        assert row is not None
        assert json.loads(row["payload_json"])["ts_ms"] == stamp
        assert row["created_ms"] == local.now[0], "fresh insertion time is not the original source time"
        samples.append(dict(id=result.id, seq=row["seq"], token=token, ts_ms=stamp, offset=offset))
    # Seed the documented per-session setting in the temporary DB. No expiry
    # helper is called and no source payload is edited to encode an answer.
    with store._tx() as db:
        db.execute("UPDATE sessions SET retention_days=? WHERE id='wx96:synthetic-peer'", (session_days,))
    assert store.con.execute("SELECT retention_days FROM sessions WHERE id='wx96:synthetic-peer'").fetchone()[0] == session_days
    return samples


def source_evidence(store):
    return [tuple(row) for row in store.con.execute(
        "SELECT seq,message_id,account_id,native_uid,identity_epoch,ext_msg_id,fingerprint,historical,created_ms "
        "FROM native_capture_source ORDER BY seq")]


def views(local, samples):
    observed = []
    for item in samples:
        payload = json.loads(local.store.con.execute("SELECT payload_json FROM native_capture_source WHERE seq=?",
                                                     (item["seq"],)).fetchone()[0])
        hits = local.store.con.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?",
                                      ('"' + item["token"] + '"',)).fetchall()
        assert payload["ts_ms"] == item["ts_ms"]
        observed.append(dict(offset_ms=item["offset"], message=local.store.get_message(item["id"]) is not None,
            fts_hits=len(hits), source_expired=local.store.capture_source_expired(item["seq"], now_ms=local.now[0]),
            source_body=item["token"] in json.dumps(payload)))
    return observed


def expected_views():
    return [dict(offset_ms=offset, message=not expired, fts_hits=int(not expired),
                 source_expired=expired, source_body=not expired)
            for offset, expired in zip(OFFSETS, EXPIRED)]


@pytest.mark.parametrize("global_days,account_days,session_days,effective_days", [
    (30, None, None, 30),
    (7, None, None, 7),
    (30, 14, None, 14),
    (7, 14, None, 14),
    (30, 14, 7, 7),
    (7, 14, 30, 30),
])
def test_scoped_override_keeps_message_fts_source_judgment_and_body_on_same_ms_boundary(
        local, global_days, account_days, session_days, effective_days):
    maintenance = service(local, global_days)
    samples = seed_boundaries(local, effective_days, account_days, session_days, phase="ordinary")
    before = source_evidence(local.store)
    predicates = [local.store.capture_source_expired(item["seq"], now_ms=local.now[0]) for item in samples]
    maintenance.cleanup_once()
    after = views(local, samples)
    assert source_evidence(local.store) == before, "cleanup must keep source identity/fingerprint/MAX(seq)"
    observed = dict(before_cleanup=predicates, after_cleanup=after)
    expected = dict(before_cleanup=list(EXPIRED), after_cleanup=expected_views())
    print("SCOPED_OVERRIDE", {"global": global_days, "account": account_days,
          "session": session_days, "expected_days": effective_days, "observed": observed})
    assert observed == expected, "scope precedence is session override, then account, then global; not min"


class PressureUntilCompletedCap:
    """DiskProbe boundary: pressure clears after the real requested cleanup pass.

    Audit is only observed to release synthetic disk pressure; this probe never
    computes expiry, changes retention settings, or invokes a cleanup method.
    """
    def __init__(self, store, cap):
        self.store, self.cap, self.recovered = store, cap, False

    def free_mb(self, path):
        completed = self.store.con.execute(
            "SELECT 1 FROM audit_log WHERE action='retention.cleanup' "
            "AND json_extract(detail_json,'$.retention_days')=? LIMIT 1", (self.cap,)).fetchone()
        return 100000 if self.recovered or completed else 500


@pytest.mark.parametrize("global_days,account_days,session_days,critical_cap,effective_days", [
    (30, None, None, 14, 14),
    (30, None, None, 7, 7),
    (30, None, 3, 14, 3),
    (3, None, None, 14, 3),
    (7, 14, 30, 14, 14),
])
def test_critical_cap_only_tightens_scoped_lifetime_and_does_not_rebound_after_disk_recovery(
        local, global_days, account_days, session_days, critical_cap, effective_days):
    disk = PressureUntilCompletedCap(local.store, critical_cap)
    maintenance = service(local, global_days, disk=disk)
    samples = seed_boundaries(local, effective_days, account_days, session_days, phase="pressure")
    before = source_evidence(local.store)
    pressure = maintenance.check_watermark()
    assert pressure["level"] == "critical"
    during = views(local, samples)
    assert source_evidence(local.store) == before
    # Recover through the same public health entry; do not hand-set the service
    # level or its effective days. New arrivals then test the retained cap, not
    # merely the irreversibility of an already erased tombstone.
    disk.recovered = True
    assert maintenance.check_watermark()["level"] == "normal"
    late = seed_boundaries(local, effective_days, account_days, session_days, phase="recovered")
    evidence = source_evidence(local.store)
    late_predicates = [local.store.capture_source_expired(item["seq"], now_ms=local.now[0]) for item in late]
    maintenance.cleanup_once()
    recovered = views(local, late)
    assert source_evidence(local.store) == evidence
    observed = dict(critical=during, recovered_before_cleanup=late_predicates, recovered=recovered)
    expected = dict(critical=expected_views(), recovered_before_cleanup=list(EXPIRED), recovered=expected_views())
    print("SCOPED_CRITICAL", {"global": global_days, "account": account_days, "session": session_days,
          "cap": critical_cap, "expected_days": effective_days, "observed": observed})
    assert observed == expected, "critical adds a persistent upper cap; it must neither replace overrides nor widen a shorter period"
