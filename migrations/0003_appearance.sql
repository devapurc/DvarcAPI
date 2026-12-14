-- Player appearance library: skins and capes stored in R2 with metadata in D1.
CREATE TABLE IF NOT EXISTS appearance_assets (
  id TEXT PRIMARY KEY,
  token_hash TEXT NOT NULL,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT 'CLASSIC',
  sha256 TEXT NOT NULL,
  r2_key TEXT NOT NULL,
  size INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(token_hash, kind, sha256)
);

CREATE INDEX IF NOT EXISTS idx_appearance_assets_token ON appearance_assets(token_hash, kind);

CREATE TABLE IF NOT EXISTS appearance_selections (
  username_key TEXT PRIMARY KEY,
  username TEXT NOT NULL,
  token_hash TEXT NOT NULL,
  skin_id TEXT,
  cape_id TEXT,
  updated_at TEXT NOT NULL
);
