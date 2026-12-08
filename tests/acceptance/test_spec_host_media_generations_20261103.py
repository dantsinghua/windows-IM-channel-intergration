"""One locked inline-compound gate; actual canonical Store/MediaStore/host path."""
import json
from types import SimpleNamespace

from qtrade_agent.app import AgentApp
from qtrade_agent.media import MediaStore
from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from relay.protocol import ProtocolError
from test_spec_replica_depth_20261102 import local, observe, BODY, START, DAY


def test_inline_expiry_keeps_canonical_text_and_control_but_never_exports_media_missing_skeleton(local):
    media = MediaStore(local.store, media_dir=str(local.root / "media"), clock=lambda: int(local.now[0] * 1000))
    items = []
    for i in range(2):
        raw = b"\x89PNG\r\n\x1a\nsynthetic-inline-" + str(i).encode()
        value = media.put_bytes(raw, kind="image", origin={"ref": f"synthetic-inline-{i}"})
        items.append({"media_id": value["media_id"], "kind": "image", "state": "ready"})
    carrier = SimpleNamespace(store=local.store, media=media)
    local.host.media_provider = lambda data: AgentApp._xunjia_institution_media(carrier, data)
    observed = observe(local, media=items)
    local.host._flush_native()
    target = observed["event_id"]
    canonical = tuple(local.store.con.execute("SELECT id,text,ts_ms,fingerprint FROM messages").fetchone())
    with local.host._db() as db:
        host_before = json.loads(db.execute("SELECT body FROM host_event WHERE event_id=?", (target,)).fetchone()[0])
        assert len(host_before["attachments"]) == 2 and all(a.get("content_base64") for a in host_before["attachments"])
    def control():
        with local.transport.store.db() as db:
            return (tuple(db.execute("SELECT id,seq,original_hash,uploaded,replay FROM tx_event WHERE id=?", (target,)).fetchone()),
                    tuple(db.execute("SELECT id,fingerprint,first_at,last_at,attempts,acked FROM ip_delivery WHERE id=?", (target,)).fetchone()))
    before = control()
    local.now[0] = START + 8 * DAY
    MaintenanceService(local.store, cfg=RetentionConfig(messages_days=30, media_days=7),
        data_dir=str(local.root), disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()
    local.host._flush_native()
    assert tuple(local.store.con.execute("SELECT id,text,ts_ms,fingerprint FROM messages").fetchone()) == canonical
    assert len(local.store.con.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", ('"' + BODY + '"',)).fetchall()) == 1
    assert all(media.get(item["media_id"])["status"] == "expired" for item in items)
    assert control() == before
    with local.host._db() as db:
        host_after = json.loads(db.execute("SELECT body FROM host_event WHERE event_id=?", (target,)).fetchone()[0])
        assert db.execute("SELECT published FROM host_event WHERE event_id=?", (target,)).fetchone()[0] == 1
    with local.transport.store.db() as db:
        event_after = json.loads(db.execute("SELECT data FROM tx_event WHERE id=?", (target,)).fetchone()[0])
        remaining_bytes = bool(db.execute("SELECT blob FROM tx_packet WHERE id=?", ("event-" + target,)).fetchone()[0])
        remaining_bytes |= bool(db.execute("SELECT blob FROM ip_delivery WHERE id=?", (target,)).fetchone()[0])
    assert host_after["text"] == BODY and event_after["text"] == BODY
    sent = len(local.transport.outbound.sent)
    try:
        local.transport.queue_replay(1, 1)
        local.transport.flush_events()
    except ProtocolError:
        pass
    result = dict(retained_ciphertext=remaining_bytes,
        host_inline=any(a.get("content_base64") for a in host_after["attachments"]),
        shared_inline=any(a.get("content_base64") for a in event_after["attachments"]),
        replayed=len(local.transport.outbound.sent) != sent)
    print("INLINE_EXPIRY", result)
    assert result == dict(retained_ciphertext=False, host_inline=False, shared_inline=False, replayed=False), \
        "expired media must not erase canonical text or allow the old immutable packet/skeleton to leave"


# Additional host-only batch. The original gate above remains byte-identical.
import asyncio
import hashlib
import sqlite3

import pytest

from qtrade_agent.events import message_payload
from qtrade_agent.media import FakeDownloader, ref_key
from qtrade_agent.models import Message, Session
from qtrade_agent.store import Store


def _raw(*, chunked=False, suffix=b"0"):
    return b"\x89PNG\r\n\x1a\n" + (b"x" * (2 * 1024 * 1024) if chunked else b"synthetic-inline-") + suffix


def _wire_media(local, raws):
    downloader = FakeDownloader()
    media = MediaStore(local.store, media_dir=str(local.root / "media"), downloader=downloader,
                       clock=lambda: int(local.now[0] * 1000))
    carrier = SimpleNamespace(store=local.store, media=media)
    local.host.media_provider = lambda event: AgentApp._xunjia_institution_media(carrier, event)
    rig = SimpleNamespace(media=media, downloader=downloader, ids=[], raws=raws, carrier=carrier)
    for i, raw in enumerate(raws):
        origin = {"ref": f"synthetic-host-resource-{i}"}
        downloader.blobs[ref_key(origin)] = raw
        mid = media.note(kind="image", origin=origin)
        ready = asyncio.run(media.fetch_into(mid))
        assert ready["status"] == "ready"
        assert media.get(mid)["ready_ms"] == int(local.now[0] * 1000)
        rig.ids.append(mid)
    return rig


def _publish(local, rig, ext, *, account="qd90", host=None):
    host = host or local.host
    msg = Message(account_id=account, channel="qidian", session=Session(account, "20002", "private"),
        dir="in", type="text", text=BODY, ts_ms=int(local.now[0] * 1000), source="qidian_db",
        ext_msg_id=ext, media=[{"media_id": mid, "kind": "image", "state": "ready"} for mid in rig.ids])
    msg.id = local.store.ingest(msg, now_ms=int(local.now[0] * 1000)).id
    host.observe(event="message", payload=message_payload(msg, late_after_s=60), account_id=account,
                 channel="qidian", event_id="ws-" + ext, source_seq=1)
    host._flush_native()
    with host._db() as db:
        rows = db.execute("SELECT event_id,body,published FROM host_event").fetchall()
        row = next(row for row in rows if json.loads(row["body"]).get("ext_msg_id") == ext)
        assert row["published"] == 1
    return SimpleNamespace(message=msg, event_id=row["event_id"])


def _cleanup(local):
    return MaintenanceService(local.store, cfg=RetentionConfig(messages_days=30, media_days=7),
        data_dir=str(local.root), disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()


def _chunk_state(local, rig):
    sha = hashlib.sha256(rig.raws[0]).hexdigest()
    with local.transport.store.db() as db:
        packet = db.execute("SELECT blob FROM tx_packet WHERE id LIKE ? ORDER BY id", ("media-" + sha + "-%",)).fetchall()
        delivery = db.execute("SELECT blob FROM ip_delivery WHERE id LIKE ? ORDER BY id", ("media-" + sha + "-%",)).fetchall()
    assert packet and delivery, "fixture must reach real chunk packet and reliable-delivery rows"
    return dict(spool=(local.host.state_path.parent / "native-media" / sha).exists(),
                packet=any(row[0] for row in packet), delivery=any(row[0] for row in delivery))


def _controls(local):
    with local.transport.store.db() as db:
        return {table: [tuple(row) for row in db.execute(f"SELECT {columns} FROM {table} ORDER BY rowid")]
                for table, columns in {
                    "tx_event": "id,seq,original_hash,uploaded,replay", "tx_event_route": "*",
                    "ip_delivery": "id,fingerprint,first_at,last_at,attempts,acked",
                    "tx_packet": "id,fingerprint,replay", "fg_upload": "*", "tx_outbox": "*"}.items()}


def _source_deadline(local, event_id):
    with local.host._db() as db:
        return tuple(db.execute("SELECT source,source_ts_ms,session_id,deadline_ms,retired "
                                "FROM host_retention WHERE source=?", ("event:" + event_id,)).fetchone())


def test_message30_media7_real_day9_fetch_restores_chunk_generation_without_republishing_source(local):
    rig = _wire_media(local, [_raw(chunked=True)])
    original = _publish(local, rig, "generation-original")
    before = _controls(local)
    deadline = _source_deadline(local, original.event_id)
    canonical = tuple(local.store.con.execute("SELECT id,text,ts_ms,fingerprint FROM messages").fetchone())
    assert len(rig.downloader.calls) == 1
    local.now[0] = START + 8 * DAY
    _cleanup(local)
    local.host._flush_native()
    retired = _chunk_state(local, rig)
    assert rig.media.get(rig.ids[0])["status"] == "expired"
    assert local.store.get_message(original.message.id) is not None
    local.now[0] = START + 9 * DAY
    result = asyncio.run(rig.media.fetch_into(rig.ids[0]))
    assert result["status"] == "ready" and len(rig.downloader.calls) == 2
    assert rig.media.get(rig.ids[0])["ready_ms"] == int(local.now[0] * 1000)
    local.host._flush_native()
    recovered = _chunk_state(local, rig)
    assert _source_deadline(local, original.event_id) == deadline
    assert tuple(local.store.con.execute("SELECT id,text,ts_ms,fingerprint FROM messages").fetchone()) == canonical
    assert _controls(local) == before
    print("HOST_REAL_REACQUIRE", {"retired": retired, "recovered": recovered, "downloads": len(rig.downloader.calls)})
    assert retired == dict(spool=False, packet=False, delivery=False), "day8 must retire physical media before recovery can be credited"
    assert recovered == dict(spool=True, packet=True, delivery=True)


def test_new_message_reusing_ready_hash_without_fetch_does_not_extend_old_generation(local):
    rig = _wire_media(local, [_raw(chunked=True)])
    _publish(local, rig, "generation-first")
    ready_ms = rig.media.get(rig.ids[0])["ready_ms"]
    local.now[0] = START + 6 * DAY
    reused = rig.media.put_bytes(rig.raws[0], kind="image", origin={"ref": "synthetic-reuse"})
    assert reused["deduped"] is True and reused["media_id"] == rig.ids[0]
    _publish(local, rig, "generation-second")
    assert len(rig.downloader.calls) == 1 and rig.media.get(rig.ids[0])["ready_ms"] == ready_ms
    local.now[0] = START + 8 * DAY
    _cleanup(local)
    local.host._flush_native()
    assert local.store.count_messages("qd90") == 2
    assert rig.media.get(rig.ids[0])["status"] == "expired"
    assert _chunk_state(local, rig) == dict(spool=False, packet=False, delivery=False), \
        "a new message/reference without acquisition must not renew the old media generation"


def test_inline_two_real_reacquisitions_restore_only_the_complete_original_snapshot(local):
    rig = _wire_media(local, [_raw(suffix=b"a"), _raw(suffix=b"b")])
    published = _publish(local, rig, "inline-generations")
    with local.transport.store.db() as db:
        original = json.loads(db.execute("SELECT data FROM tx_event WHERE id=?", (published.event_id,)).fetchone()[0])
    before = _controls(local)
    deadline = _source_deadline(local, published.event_id)
    def packet():
        with local.transport.store.db() as db:
            return db.execute("SELECT blob FROM tx_packet WHERE id=?", ("event-" + published.event_id,)).fetchone()[0]
    local.now[0] = START + 8 * DAY
    _cleanup(local)
    local.host._flush_native()
    assert not packet(), "precondition: the old compound packet must retire before per-attachment recovery"
    local.now[0] = START + 9 * DAY
    assert asyncio.run(rig.media.fetch_into(rig.ids[0]))["status"] == "ready"
    local.host._flush_native()
    assert not packet(), "one reacquired attachment must not authorize the entire compound packet"
    assert asyncio.run(rig.media.fetch_into(rig.ids[1]))["status"] == "ready"
    local.host._flush_native()
    assert packet()
    assert local.transport.codec.unpack(bytes(packet()))["payload"] == original
    assert _controls(local) == before and _source_deadline(local, published.event_id) == deadline


def test_new_valid_origin_inserted_after_shared_cleanup_keeps_its_chunk_spool(local, monkeypatch, registered_host):
    local.store.patch_account("qd90", retention_days=7)
    rig = _wire_media(local, [_raw(chunked=True)])
    _publish(local, rig, "old-before-interleave")
    local.now[0] = START + 8 * DAY
    owner = local.host.retention_owner
    real = owner._scrub_shared
    inserted = []
    def interleave(*args, **kwargs):
        result = real(*args, **kwargs)
        if not inserted:
            inserted.append("shared-returned")
            # A separate real host admits a genuine fetch/new source between
            # the old owner's shared phase and final local-spool phase.
            origin = {"ref": "synthetic-interleaved-fetch"}
            rig.downloader.blobs[ref_key(origin)] = rig.raws[0]
            pending = rig.media.note(kind="image", origin=origin)
            fetched = asyncio.run(rig.media.fetch_into(pending))
            assert fetched["status"] == "ready"
            rig.ids = [fetched["media_id"]]
            second = registered_host(local.owner, local.store.get_account("qd90"))
            second.media_provider = local.host.media_provider
            _publish(local, rig, "new-between-cleanup-phases", host=second)
            inserted.append("new-origin-published")
        return result
    monkeypatch.setattr(owner, "_scrub_shared", interleave)
    local.host._flush_native()
    assert inserted == ["shared-returned", "new-origin-published"]
    assert rig.media.get(rig.ids[0])["ready_ms"] == int(local.now[0] * 1000)
    assert _chunk_state(local, rig) == dict(spool=True, packet=True, delivery=True)


def test_shared_phase_failure_then_store_reopen_resumes_media_retirement(local, monkeypatch):
    rig = _wire_media(local, [_raw(chunked=True)])
    _publish(local, rig, "restart-media")
    local.now[0] = START + 8 * DAY
    owner = local.host.retention_owner
    real = owner._scrub_shared
    reached = []
    def fault(*args, **kwargs):
        result = real(*args, **kwargs)
        reached.append(result)
        raise OSError("synthetic-after-shared-before-local")
    with monkeypatch.context() as patch:
        patch.setattr(owner, "_scrub_shared", fault)
        with pytest.raises(OSError, match="synthetic-after-shared-before-local"):
            local.host._flush_native()
    assert reached, "fault must follow a real shared cleanup call"
    state_path = local.host.state_path
    publication_path = local.transport.store.path
    sha = hashlib.sha256(rig.raws[0]).hexdigest()
    local.store.close()
    opened = Store(str(local.root / "agent.db"), clock=lambda: int(local.now[0] * 1000)).open()
    try:
        MaintenanceService(opened, cfg=RetentionConfig(messages_days=30, media_days=7),
            data_dir=str(local.root), disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()
        assert opened.count_messages("qd90") == 1
        with sqlite3.connect(publication_path) as db:
            remains = [row[0] for row in db.execute("SELECT blob FROM ip_delivery WHERE id LIKE ?", ("media-" + sha + "-%",))]
        assert remains and not any(remains), "reopened registered owner failed to resume media-byte retirement"
        assert not (state_path.parent / "native-media" / sha).exists()
    finally:
        opened.close()


def test_neighbor_owner_with_real_new_acquisition_keeps_its_spool_and_bytes(local, registered_host):
    local.store.patch_account("qd90", retention_days=7)
    rig = _wire_media(local, [_raw(chunked=True)])
    _publish(local, rig, "old-owner")
    local.now[0] = START + 6 * DAY
    origin = {"ref": "synthetic-neighbor-acquisition"}
    rig.downloader.blobs[ref_key(origin)] = rig.raws[0]
    pending = rig.media.note(kind="image", origin=origin)
    acquired = asyncio.run(rig.media.fetch_into(pending))
    assert acquired["status"] == "ready"
    rig.ids = [acquired["media_id"]]
    local.store.ensure_account("qd91", "qidian", state="running", self_uid="10002")
    other = registered_host(local.owner, local.store.get_account("qd91"))
    other.media_provider = local.host.media_provider
    _publish(local, rig, "neighbor-owner", account="qd91", host=other)
    sha = hashlib.sha256(rig.raws[0]).hexdigest()
    spool = other.state_path.parent / "native-media" / sha
    adapter = other.bridge.adapters["oss"]
    with adapter.store.db() as db:
        before = [tuple(row) for row in db.execute("SELECT * FROM ip_delivery ORDER BY rowid")]
    local.now[0] = START + 8 * DAY
    _cleanup(local)
    local.host._flush_native()
    assert local.store.count_messages("qd91") == 1
    assert spool.read_bytes() == rig.raws[0]
    with adapter.store.db() as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM ip_delivery ORDER BY rowid")] == before


def test_corrupt_existing_spool_is_not_claimed_for_new_media_origin(local):
    rig = _wire_media(local, [_raw(chunked=True)])
    _publish(local, rig, "before-bad-digest")
    sha = hashlib.sha256(rig.raws[0]).hexdigest()
    spool = local.host.state_path.parent / "native-media" / sha
    bad = b"synthetic-foreign-spool-bytes"
    spool.write_bytes(bad)
    sent = list(local.transport.outbound.sent)
    local.now[0] = START + DAY
    with pytest.raises(ValueError):
        _publish(local, rig, "after-bad-digest")
    assert spool.read_bytes() == bad
    assert local.transport.outbound.sent == sent
