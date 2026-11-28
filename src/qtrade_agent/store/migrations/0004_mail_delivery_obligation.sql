CREATE TABLE mail_delivery_obligation (
    id INTEGER PRIMARY KEY,
    notice_key TEXT NOT NULL,
    version_kind TEXT NOT NULL CHECK(version_kind IN ('initial','original','revoke')),
    version_key TEXT NOT NULL,
    account_id TEXT NOT NULL,
    native_uid TEXT NOT NULL,
    identity_epoch INTEGER NOT NULL CHECK(identity_epoch >= 0),
    channel TEXT NOT NULL CHECK(channel IN ('qidian','qq','wechat')),
    native_session_id TEXT NOT NULL,
    native_key TEXT NOT NULL,
    local_message_id TEXT,
    ext_msg_id TEXT NOT NULL,
    facts_json TEXT NOT NULL CHECK(json_valid(facts_json)),
    media_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(media_json)),
    route_id INTEGER,
    route_revision TEXT,
    route_snapshot_json TEXT CHECK(route_snapshot_json IS NULL OR json_valid(route_snapshot_json)),
    template_id INTEGER,
    template_version TEXT,
    template_snapshot_json TEXT CHECK(template_snapshot_json IS NULL OR json_valid(template_snapshot_json)),
    source_ts_ms INTEGER NOT NULL,
    first_seen_ms INTEGER NOT NULL,
    expires_ms INTEGER NOT NULL,
    evidence_expires_ms INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('PENDING','WAIT_MEDIA','BLOCKED','MATERIALIZED','SUPPRESSED','EXPIRED','FAILED')),
    next_attempt_ms INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    reason TEXT,
    row_revision INTEGER NOT NULL DEFAULT 1,
    updated_ms INTEGER NOT NULL,
    outbox_id INTEGER,
    UNIQUE(account_id,native_uid,identity_epoch,channel,native_session_id,native_key,version_key),
    UNIQUE(notice_key,version_key)
) STRICT;
CREATE UNIQUE INDEX mail_delivery_outbox ON mail_delivery_obligation(outbox_id) WHERE outbox_id IS NOT NULL;
CREATE INDEX mail_delivery_due ON mail_delivery_obligation(state,next_attempt_ms,id);
CREATE INDEX mail_delivery_expiry ON mail_delivery_obligation(expires_ms,id);
CREATE INDEX mail_delivery_evidence_expiry ON mail_delivery_obligation(evidence_expires_ms,id);
CREATE INDEX mail_delivery_local ON mail_delivery_obligation(local_message_id);
