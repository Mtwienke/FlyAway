CREATE TABLE airports (
    code TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE profiles (
    id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    profile TEXT NOT NULL REFERENCES profiles(id),
    provider TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','completed','partial','blocked','failed','interrupted','expired')),
    source TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    reason TEXT,
    report TEXT
);
CREATE INDEX job_queue ON jobs(state, created_at);
CREATE INDEX job_profile ON jobs(profile, created_at);
CREATE TABLE queries (
    id TEXT PRIMARY KEY,
    profile TEXT NOT NULL REFERENCES profiles(id),
    provider TEXT NOT NULL,
    data TEXT NOT NULL,
    last_attempt TEXT,
    last_success TEXT,
    last_price INTEGER
);
CREATE INDEX query_profile ON queries(profile, provider);
CREATE TABLE attempts (
    id INTEGER PRIMARY KEY,
    job TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    query TEXT NOT NULL REFERENCES queries(id),
    kind TEXT NOT NULL CHECK(kind IN ('discovery','verification')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    state TEXT NOT NULL,
    request_sent INTEGER,
    error TEXT,
    raw_gzip BLOB
);
CREATE INDEX attempt_job ON attempts(job, query, id);
CREATE TABLE itineraries (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    stable INTEGER NOT NULL,
    data TEXT NOT NULL,
    discovered_at TEXT NOT NULL
);
CREATE TABLE observations (
    id INTEGER PRIMARY KEY,
    itinerary TEXT NOT NULL REFERENCES itineraries(id),
    attempt INTEGER NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    retrieved_at TEXT NOT NULL,
    provider_offer_id TEXT,
    base_minor INTEGER,
    total_minor INTEGER,
    currency TEXT,
    total_currency TEXT,
    data TEXT NOT NULL
);
CREATE INDEX observation_itinerary ON observations(itinerary, retrieved_at);
CREATE INDEX observation_attempt ON observations(attempt);
CREATE TABLE baggage (
    observation INTEGER PRIMARY KEY REFERENCES observations(id) ON DELETE CASCADE,
    data TEXT NOT NULL
);
CREATE TABLE verifications (
    discovery INTEGER PRIMARY KEY REFERENCES observations(id) ON DELETE CASCADE,
    attempt INTEGER REFERENCES attempts(id) ON DELETE SET NULL,
    checked_at TEXT,
    outcome TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE notifications (
    id TEXT PRIMARY KEY,
    profile TEXT NOT NULL REFERENCES profiles(id),
    job TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    kind TEXT NOT NULL CHECK(kind IN ('summary','verified_alert')),
    item TEXT NOT NULL,
    total_minor INTEGER,
    created_at TEXT NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('local','pending','claimed','delivered','failed')),
    payload TEXT NOT NULL
);
CREATE INDEX notification_item ON notifications(profile, kind, item, created_at);
CREATE TABLE provider_pause (
    provider TEXT PRIMARY KEY,
    until_at TEXT NOT NULL,
    reason TEXT NOT NULL
);
PRAGMA user_version=1;
