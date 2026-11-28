"""Real host publications and shared spool bytes follow their live origins."""
import hashlib
import sqlite3

import pytest

from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from test_spec_replica_depth_20261102 import local, observe, DAY, START

RAW = b"synthetic-shared-media-bytes"
SHA = hashlib.sha256(RAW).hexdigest()
CHUNK_ID = "media-" + SHA + "-0"


def prepare_media(local):
    local.store.patch_account("qd90", retention_days=7)
    path = local.root / "media" / SHA
    path.parent.mkdir()
    path.write_bytes(RAW)
    local.store.con.execute(
        "INSERT INTO media(id,sha256,kind,mime,size,rel_path,status,ref_count,first_seen_ms,ready_ms) "
        "VALUES(7,?,'image','image/png',?,?,'ready',0,?,?)",
        (SHA, len(RAW), "media/" + SHA, START * 1000, START * 1000))
    local.host.media_provider = lambda event: {
        "media_state": "chunked", "media": event["media"],
        "attachments": [{"sha256": SHA, "size": len(RAW), "mime": "image/png"}],
        "_media_blobs": {SHA: RAW}}


def publish(local, ext, media_id=7):
    observe(local, ext=ext, media=[{"media_id": media_id, "state": "ready", "kind": "image"}])
    local.host._flush_native()
    with local.host._db() as db:
        assert db.execute("SELECT count(*) FROM host_event WHERE published=1").fetchone()[0] >= 1
    assert (local.host.state_path.parent / "native-media" / SHA).read_bytes() == RAW


def clean(local):
    MaintenanceService(local.store, cfg=RetentionConfig(messages_days=7), data_dir=str(local.root),
        disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()
    local.host._flush_native()


def chunk_bytes(local):
    with sqlite3.connect(local.transport.store.path) as db:
        row = db.execute("SELECT blob FROM ip_delivery WHERE id=?", (CHUNK_ID,)).fetchone()
    assert row is not None, "fixture must reach the real shared chunk delivery row"
    return row[0]


@pytest.mark.parametrize("days,has_live_reference", [(8, True), (14, False)])
def test_shared_chunk_and_spool_respect_all_valid_origins(local, days, has_live_reference):
    prepare_media(local)
    publish(local, "older-media-origin")
    local.now[0] = START + 6 * DAY
    # A verified reacquisition of the same content refreshes media readiness;
    # it does not refresh the old message's seven-day source lifetime.
    local.store.con.execute("UPDATE media SET ready_ms=? WHERE id=7", (int(local.now[0] * 1000),))
    publish(local, "newer-media-origin")
    assert local.store.count_messages("qd90") == 2
    with local.transport.store.db() as db:
        before = tuple(db.execute(
            "SELECT id,fingerprint,first_at,last_at,attempts,acked FROM ip_delivery WHERE id=?",
            (CHUNK_ID,)).fetchone())
    local.now[0] = START + days * DAY
    clean(local)
    assert local.store.count_messages("qd90") == int(has_live_reference)
    with local.transport.store.db() as db:
        assert tuple(db.execute(
            "SELECT id,fingerprint,first_at,last_at,attempts,acked FROM ip_delivery WHERE id=?",
            (CHUNK_ID,)).fetchone()) == before
    spool = local.host.state_path.parent / "native-media" / SHA
    if has_live_reference:
        assert chunk_bytes(local), "an expired neighbor removed bytes owned by a live source"
        assert spool.read_bytes() == RAW
    else:
        assert not chunk_bytes(local), "shared chunk survived after every origin expired"
        assert not spool.exists(), "unreferenced expired host spool was abandoned"


def test_new_valid_origin_can_reuse_same_content_after_old_origin_expired(local):
    prepare_media(local)
    publish(local, "first-media-origin")
    local.now[0] = START + 8 * DAY
    clean(local)
    assert not chunk_bytes(local), "old origin must actually expire before testing reacquisition"
    # Reacquisition is a new valid source, not a replay of the expired event.
    path = local.root / "media" / SHA
    path.write_bytes(RAW)
    row = local.store.con.execute("SELECT id FROM media WHERE sha256=?", (SHA,)).fetchone()
    media_id = row[0] if row else 8
    if row:
        local.store.con.execute("UPDATE media SET status='ready',ready_ms=? WHERE id=?",
                               (int(local.now[0] * 1000), media_id))
    else:
        local.store.con.execute(
            "INSERT INTO media(id,sha256,kind,mime,size,rel_path,status,ref_count,first_seen_ms,ready_ms) "
            "VALUES(? ,?,'image','image/png',?,?,'ready',0,?,?)",
            (media_id, SHA, len(RAW), "media/" + SHA, int(local.now[0] * 1000), int(local.now[0] * 1000)))
    publish(local, "new-media-origin", media_id)
    assert chunk_bytes(local), "new valid source cannot publish identical media after prior retirement"
