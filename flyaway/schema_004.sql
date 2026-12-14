-- A report can outlive the n8n execution which submitted its searches.
CREATE TABLE monitor_batches (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    day TEXT NOT NULL,
    source TEXT NOT NULL,
    evaluation INTEGER NOT NULL,
    jobs TEXT NOT NULL CHECK(json_valid(jobs)),
    skipped TEXT NOT NULL CHECK(json_valid(skipped)),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','claimed','delivered','failed')),
    claim TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX monitor_scope ON monitor_batches(scope);
CREATE INDEX monitor_outbox ON monitor_batches(status,source,day);
PRAGMA user_version=4;
