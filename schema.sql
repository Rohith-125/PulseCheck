-- PulseCheck SQLite schema
-- Local-first storage for monitored endpoints and their check results.

PRAGMA foreign_keys = ON;

-- Monitored HTTP endpoint / webhook target.
CREATE TABLE IF NOT EXISTS endpoints (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT    NOT NULL,
    url              TEXT    NOT NULL,
    method           TEXT    NOT NULL DEFAULT 'GET', -- e.g. GET, POST, HEAD
    interval_seconds INTEGER NOT NULL DEFAULT 60 CHECK (interval_seconds > 0),
    timeout_seconds  REAL    NOT NULL DEFAULT 10.0 CHECK (timeout_seconds > 0),
    max_retries      INTEGER NOT NULL DEFAULT 0 CHECK (max_retries >= 0),
    is_active        INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- One row per check attempt outcome (after retries are resolved).
CREATE TABLE IF NOT EXISTS check_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint_id   INTEGER NOT NULL,
    status_code   INTEGER,          -- NULL when the request never received an HTTP response
    latency_ms    REAL,             -- Total latency for the successful/last attempt, in milliseconds
    is_success    INTEGER NOT NULL CHECK (is_success IN (0, 1)),
    attempts      INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    error_message TEXT,             -- NULL on success; error/exception summary on failure
    checked_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (endpoint_id) REFERENCES endpoints (id) ON DELETE CASCADE
);

-- Supports fetching recent logs and time-window metrics per endpoint.
CREATE INDEX IF NOT EXISTS idx_check_logs_endpoint_checked_at
    ON check_logs (endpoint_id, checked_at DESC);
