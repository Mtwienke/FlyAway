-- Additive: old records (including provider-specific itinerary IDs) stay byte for byte intact.
CREATE TABLE observation_sources (
    observation INTEGER PRIMARY KEY REFERENCES observations(id),
    provider TEXT NOT NULL,
    mode TEXT NOT NULL,
    market TEXT,
    physical_key TEXT,
    fare_key TEXT,
    quote_key TEXT,
    event TEXT NOT NULL,
    repeated_of INTEGER REFERENCES observations(id),
    observed_at TEXT,
    expires_at TEXT
);
CREATE INDEX fare_events ON observation_sources(fare_key, observation);
CREATE INDEX cached_events ON observation_sources(quote_key, observation) WHERE mode='cached';
CREATE INDEX physical_matches ON observation_sources(physical_key);
CREATE TABLE enrichments (
    id INTEGER PRIMARY KEY,
    itinerary TEXT NOT NULL REFERENCES itineraries(id),
    source TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    data TEXT NOT NULL CHECK(json_valid(data))
);
CREATE TABLE request_usage (
    attempt INTEGER PRIMARY KEY REFERENCES attempts(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    started_at TEXT NOT NULL,
    page INTEGER NOT NULL,
    cost_micros INTEGER NOT NULL,
    rate_remaining INTEGER,
    rate_reset INTEGER
);
CREATE INDEX request_window ON request_usage(provider,started_at);
CREATE INDEX request_repeat ON request_usage(provider,fingerprint,started_at);
CREATE INDEX attempt_evidence ON attempts(query,started_at);
CREATE TABLE decisions (
    job TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    strategy TEXT NOT NULL,
    shadow INTEGER NOT NULL,
    decided_at TEXT NOT NULL,
    query TEXT NOT NULL,
    data TEXT NOT NULL,
    position INTEGER,
    score REAL,
    reason TEXT NOT NULL,
    PRIMARY KEY(job,shadow,query)
);
CREATE INDEX decisions_by_query ON decisions(query,decided_at);
PRAGMA user_version=3;
