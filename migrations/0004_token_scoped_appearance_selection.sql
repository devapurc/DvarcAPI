-- A launcher installation has one appearance selection shared by all of its
-- bound usernames. Preserve one row per token while removing username scope.
CREATE TABLE IF NOT EXISTS appearance_selections_by_token (
  token_hash TEXT PRIMARY KEY,
  skin_id TEXT,
  cape_id TEXT,
  updated_at TEXT NOT NULL
);

INSERT OR REPLACE INTO appearance_selections_by_token
  (token_hash, skin_id, cape_id, updated_at)
SELECT token_hash, skin_id, cape_id, updated_at
FROM appearance_selections
WHERE token_hash IS NOT NULL;

DROP TABLE appearance_selections;
ALTER TABLE appearance_selections_by_token RENAME TO appearance_selections;
