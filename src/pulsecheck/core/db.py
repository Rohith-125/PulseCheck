"""SQLite data-access layer for PulseCheck.

This module owns database connections, schema initialization, and CRUD/query
helpers. It uses only the Python stdlib (`sqlite3`) and contains no web or
polling logic.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator, Iterable

# Default DB lives in the current working directory; override with PULSECHECK_DB.
DEFAULT_DB_PATH = Path(os.environ.get("PULSECHECK_DB", "pulsecheck.db"))
SCHEMA_PATH = Path(__file__).resolve().parents[3] / "schema.sql"


def _resolve_db_path(db_path: str | Path | None = None) -> str | Path:
    """Resolve the database path, falling back to the configured default."""
    return DEFAULT_DB_PATH if db_path is None else db_path


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Create a new SQLite connection with sensible defaults.

    Args:
        db_path: Path to the SQLite database file, or ":memory:".

    Returns:
        A sqlite3 connection with Row factory and foreign keys enabled.
    """
    path = _resolve_db_path(db_path)
    # check_same_thread=False allows use from FastAPI/async contexts; we still
    # serialize access by using short-lived connections per operation.
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_conn(db_path: str | Path | None = None) -> Generator[sqlite3.Connection, None, None]:
    """Context manager yielding a connection that commits on success."""
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def _rows_to_dicts(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def init_db(db_path: str | Path | None = None) -> None:
    """Initialize the database schema (idempotent)."""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with get_conn(db_path) as conn:
        conn.executescript(schema_sql)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def create_endpoint(
    *,
    name: str,
    url: str,
    method: str = "GET",
    interval_seconds: int = 60,
    timeout_seconds: float = 10.0,
    max_retries: int = 0,
    is_active: bool = True,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Insert a new endpoint and return the created row as a dict."""
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO endpoints (name, url, method, interval_seconds, timeout_seconds, max_retries, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                url,
                method.upper(),
                int(interval_seconds),
                float(timeout_seconds),
                int(max_retries),
                1 if is_active else 0,
            ),
        )
        endpoint_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM endpoints WHERE id = ?", (endpoint_id,)).fetchone()
    created = _row_to_dict(row)
    assert created is not None  # just inserted
    return created


def list_endpoints(
    *,
    active_only: bool = False,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return endpoints ordered by id (ascending)."""
    query = "SELECT * FROM endpoints"
    params: tuple[Any, ...] = ()
    if active_only:
        query += " WHERE is_active = 1"
    query += " ORDER BY id ASC"
    with get_conn(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
    return _rows_to_dicts(rows)


def get_endpoint(endpoint_id: int, *, db_path: str | Path | None = None) -> dict[str, Any] | None:
    """Return a single endpoint by id, or None if not found."""
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM endpoints WHERE id = ?", (endpoint_id,)).fetchone()
    return _row_to_dict(row)


def update_endpoint(
    endpoint_id: int,
    *,
    db_path: str | Path | None = None,
    **fields: Any,
) -> dict[str, Any] | None:
    """Update an endpoint's mutable fields and return the updated row.

    Supported fields: name, url, method, interval_seconds, timeout_seconds,
    max_retries, is_active. Unknown fields are ignored.
    """
    allowed = {
        "name",
        "url",
        "method",
        "interval_seconds",
        "timeout_seconds",
        "max_retries",
        "is_active",
    }
    updates: dict[str, Any] = {}
    for key, value in fields.items():
        if key not in allowed:
            continue
        if key == "method" and isinstance(value, str):
            updates[key] = value.upper()
        elif key == "is_active":
            updates[key] = 1 if bool(value) else 0
        elif key in {"interval_seconds", "max_retries"}:
            updates[key] = int(value)
        elif key == "timeout_seconds":
            updates[key] = float(value)
        else:
            updates[key] = value

    if not updates:
        return get_endpoint(endpoint_id, db_path=db_path)

    set_clause = ", ".join(f"{col} = ?" for col in updates)
    params = [*updates.values(), endpoint_id]
    with get_conn(db_path) as conn:
        cur = conn.execute(f"UPDATE endpoints SET {set_clause} WHERE id = ?", params)
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM endpoints WHERE id = ?", (endpoint_id,)).fetchone()
    return _row_to_dict(row)


def delete_endpoint(endpoint_id: int, *, db_path: str | Path | None = None) -> bool:
    """Delete an endpoint (and its logs via FK cascade). Returns True if deleted."""
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM endpoints WHERE id = ?", (endpoint_id,))
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Check logs
# ---------------------------------------------------------------------------


def insert_check_log(
    *,
    endpoint_id: int,
    status_code: int | None,
    latency_ms: float | None,
    is_success: bool,
    attempts: int,
    error_message: str | None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Insert a check log row and return it."""
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO check_logs (endpoint_id, status_code, latency_ms, is_success, attempts, error_message)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                endpoint_id,
                status_code,
                latency_ms,
                1 if is_success else 0,
                int(attempts),
                error_message,
            ),
        )
        log_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM check_logs WHERE id = ?", (log_id,)).fetchone()
    created = _row_to_dict(row)
    assert created is not None
    return created


def get_endpoint_logs(
    endpoint_id: int,
    *,
    limit: int = 200,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return recent check logs for an endpoint (newest first)."""
    safe_limit = max(1, min(int(limit), 1000))
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM check_logs
            WHERE endpoint_id = ?
            ORDER BY checked_at DESC, id DESC
            LIMIT ?
            """,
            (endpoint_id, safe_limit),
        ).fetchall()
    return _rows_to_dicts(rows)


def clear_logs(*, endpoint_id: int | None = None, db_path: str | Path | None = None) -> int:
    """Delete logs. If endpoint_id is given, only that endpoint's logs.

    Returns the number of deleted rows.
    """
    with get_conn(db_path) as conn:
        if endpoint_id is None:
            cur = conn.execute("DELETE FROM check_logs")
        else:
            cur = conn.execute("DELETE FROM check_logs WHERE endpoint_id = ?", (endpoint_id,))
        return int(cur.rowcount)


# ---------------------------------------------------------------------------
# Demo seeding
# ---------------------------------------------------------------------------


def seed_demo_endpoints(
    *,
    base_url: str = "http://127.0.0.1:8000",
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Insert default demo endpoints pointing at local mock routes if DB is empty.

    This is safe to call on every startup: it only seeds when there are no
    endpoints yet.
    """
    existing = list_endpoints(db_path=db_path)
    if existing:
        return existing

    demos = [
        {
            "name": "Mock: Fast",
            "url": f"{base_url.rstrip('/')}/mock/fast",
            "method": "GET",
            "interval_seconds": 15,
            "timeout_seconds": 5.0,
            "max_retries": 1,
        },
        {
            "name": "Mock: Slow",
            "url": f"{base_url.rstrip('/')}/mock/slow",
            "method": "GET",
            "interval_seconds": 20,
            "timeout_seconds": 5.0,
            "max_retries": 1,
        },
        {
            "name": "Mock: Flaky (retries)",
            "url": f"{base_url.rstrip('/')}/mock/flaky",
            "method": "GET",
            "interval_seconds": 15,
            "timeout_seconds": 5.0,
            "max_retries": 2,
        },
        {
            "name": "Mock: Down",
            "url": f"{base_url.rstrip('/')}/mock/down",
            "method": "GET",
            "interval_seconds": 30,
            "timeout_seconds": 2.0,
            "max_retries": 2,
        },
    ]

    created: list[dict[str, Any]] = []
    for demo in demos:
        created.append(create_endpoint(db_path=db_path, **demo))
    return created
