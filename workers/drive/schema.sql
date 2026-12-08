-- D1 schema for the nougen-drive worker (Drive-backed memory for people
-- without a computer). Every row carries its tenant_id and every query filters
-- on it. Titles, tags and bodies are AES-GCM ciphertext; search uses a blind
-- index of HMAC'd words, so D1 never holds readable memory text.
CREATE TABLE IF NOT EXISTS tenants (
  id          TEXT PRIMARY KEY,
  email       TEXT NOT NULL UNIQUE,
  token_hash  TEXT NOT NULL,
  refresh_enc TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shards (
  tenant_id  TEXT NOT NULL,
  id         INTEGER NOT NULL,
  event_type TEXT NOT NULL,
  title_enc  TEXT NOT NULL,
  tags_enc   TEXT NOT NULL,
  body_enc   TEXT NOT NULL,
  created_at TEXT NOT NULL,
  utility    REAL NOT NULL DEFAULT 0,
  drive_id   TEXT,
  PRIMARY KEY (tenant_id, id)
);
-- Shards the person forgot (id and time only, no content). Ids here are never
-- reused, and restore_from_drive deletes any file still holding one.
CREATE TABLE IF NOT EXISTS forgotten (
  tenant_id  TEXT NOT NULL,
  id         INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, id, created_at)
);
CREATE TABLE IF NOT EXISTS terms (
  tenant_id TEXT NOT NULL,
  shard_id  INTEGER NOT NULL,
  h         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS relay_legs (
  tenant_id  TEXT NOT NULL,
  leg_id     TEXT NOT NULL,
  doc_enc    TEXT NOT NULL,
  claim_enc  TEXT,
  ack_enc    TEXT,
  created_at TEXT NOT NULL,
  closed_at  TEXT,
  PRIMARY KEY (tenant_id, leg_id)
);
CREATE INDEX IF NOT EXISTS terms_lookup ON terms (tenant_id, h);
CREATE INDEX IF NOT EXISTS shards_recent ON shards (tenant_id, created_at);
