-- Action acknowledgements come only from a trusted native callback. Preserve
-- competing claims instead of silently choosing the first writer.
CREATE TABLE qidian_action (
    trace_id TEXT NOT NULL, native_id TEXT NOT NULL, occurred_at REAL NOT NULL,
    PRIMARY KEY (trace_id, native_id, occurred_at)
);
CREATE INDEX qidian_action_native ON qidian_action(native_id);
CREATE INDEX commands_institution_key ON commands(account_id,idempotency_key,identity_epoch);
