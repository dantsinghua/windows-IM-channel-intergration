-- Match dispatch and receipt state to the inbox row's lifecycle.
CREATE TABLE mail_pending_commands (
  inbox_id INTEGER PRIMARY KEY REFERENCES mail_inbox(id) ON DELETE CASCADE,
  identity_epoch INTEGER NOT NULL CHECK (identity_epoch >= 0),
  payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
  result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
  next_attempt_ms INTEGER NOT NULL DEFAULT 0
) STRICT;
