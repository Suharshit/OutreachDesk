CREATE TABLE IF NOT EXISTS events (
  id    INTEGER PRIMARY KEY AUTOINCREMENT,
  token TEXT NOT NULL,
  type  TEXT NOT NULL,      -- open | click
  url   TEXT DEFAULT '',
  ua    TEXT DEFAULT '',
  at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_id ON events(id);
