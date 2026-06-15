-- Phase 10: schema version tracking for operability upgrades.
CREATE TABLE IF NOT EXISTS schema_version (
  id      INTEGER PRIMARY KEY CHECK (id = 1),
  version INTEGER NOT NULL
);

INSERT OR IGNORE INTO schema_version (id, version) VALUES (1, 9);
UPDATE schema_version SET version = 10 WHERE id = 1;
