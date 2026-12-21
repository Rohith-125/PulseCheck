# PulseCheck — Agent/Contributor Architecture Guide

PulseCheck is a **local-first API & Webhook Reliability Monitor**. The codebase is intentionally small, modular, and testable.

## Tech Stack
- **Python 3.11+**
- **FastAPI** + **uvicorn** for the HTTP API (Milestone 2+)
- **httpx (async)** for endpoint polling
- **SQLite** via the stdlib `sqlite3` module (no heavy ORM)
- **pytest** for tests
- **Single-file frontend** at `web/index.html` (Tailwind CDN + Chart.js)

## Directory Layout

```
PulseCheck/
├── AGENTS.md
├── requirements.txt
├── schema.sql
├── src/
│   └── pulsecheck/
│       ├── __init__.py
│       ├── app.py              # FastAPI app: routes, request/response models, wiring
│       └── core/
│           ├── __init__.py
│           ├── db.py           # SQLite connection/helpers, schema init, CRUD queries
│           ├── poller.py       # Async polling engine (scheduling, httpx checks, retries)
│           └── metrics.py      # Pure metric computations (no I/O, no DB)
├── web/
│   └── index.html              # Single-file dashboard UI
└── tests/
    ├── test_metrics.py
    ├── test_db.py
    └── test_poller.py
```

## Separation of Concerns (enforced)

### `src/pulsecheck/core/` — domain & infrastructure primitives
- **No FastAPI imports.** Core must be usable without the web layer.
- **`metrics.py`**: Pure functions only. Input is plain Python data (lists of dicts/records); output is numbers/dicts. No DB access, no network, no global state. This makes it trivially unit-testable.
- **`db.py`**: Owns SQLite connections, schema loading (`schema.sql`), and all SQL queries. Exposes small, explicit functions (e.g., `insert_endpoint`, `list_check_logs`). No HTTP or polling logic.
- **`poller.py`**: Owns the async polling loop. Uses `httpx` to perform checks, applies retry/timeout rules, and records results via `db.py`. No route definitions.

### `src/pulsecheck/app.py` — API layer
- FastAPI routes, Pydantic request/response models, dependency wiring.
- Routes should be thin: validate input, call `core` functions, return results.
- No business/math logic in routes; delegate to `core/`.

### `web/index.html` — frontend
- Single static file. Talks to the FastAPI JSON API.
- No build step.

### `tests/` — automated tests
- Mirror the module under test (`test_metrics.py` for `core/metrics.py`, etc.).
- Prefer pure unit tests for `core/metrics.py` and `core/` logic.
- Use temporary SQLite databases (or in-memory) for DB tests; never touch a real user DB.
- Avoid network in unit tests; mock `httpx` for poller tests.

## Design Principles
1. **Pure core, thin edges.** Keep computation and I/O separated.
2. **Explicit over magical.** Plain functions and SQL; no hidden ORM behavior.
3. **Typed and documented.** Use type hints and short docstrings for public functions.
4. **Local-first.** Everything runs on the user's machine with SQLite; no external services required.
5. **Small, testable units.** Each module should be verifiable in isolation.

## Running (once later milestones are in place)
```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
pip install -r requirements.txt
uvicorn pulsecheck.app:app --reload --app-dir src
pytest -q
```

## Adding Features
- New metric? Add a pure function in `core/metrics.py` + tests in `tests/test_metrics.py`.
- New endpoint field? Update `schema.sql`, `core/db.py`, and the API models in `app.py` together.
- New route? Keep it in `app.py`; put logic in `core/`. 
