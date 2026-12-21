"""FastAPI application for PulseCheck.

This module defines the HTTP API and demo mock routes. Business logic lives in
`pulsecheck.core`; routes stay thin (validate input, call core, return results).
"""

from __future__ import annotations

import asyncio
import os
import random
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from pulsecheck.core import db
from pulsecheck.core.metrics import summarize
from pulsecheck.core.poller import PollingManager, probe_once

DB_PATH = os.environ.get("PULSECHECK_DB", str(db.DEFAULT_DB_PATH))
WEB_DIR = Path(__file__).resolve().parents[2] / "web"
INDEX_HTML = WEB_DIR / "index.html"


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class EndpointCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    url: str = Field(..., min_length=1, max_length=2000)
    method: str = Field(default="GET", min_length=1, max_length=16)
    interval_seconds: int = Field(default=60, ge=5, le=3600)
    timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    max_retries: int = Field(default=0, ge=0, le=10)
    is_active: bool = True


class EndpointUpdate(BaseModel):
    """Partial update for an endpoint (all fields optional)."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    url: str | None = Field(default=None, min_length=1, max_length=2000)
    method: str | None = Field(default=None, min_length=1, max_length=16)
    interval_seconds: int | None = Field(default=None, ge=5, le=3600)
    timeout_seconds: float | None = Field(default=None, gt=0, le=120)
    max_retries: int | None = Field(default=None, ge=0, le=10)
    is_active: bool | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _endpoint_with_metrics(endpoint: dict[str, Any], *, logs_limit: int = 200) -> dict[str, Any]:
    """Attach computed metrics and latest status to an endpoint record."""
    logs = db.get_endpoint_logs(endpoint["id"], limit=logs_limit, db_path=DB_PATH)
    latest = logs[0] if logs else None
    return {
        **endpoint,
        "metrics": summarize(logs),
        "latest_check": latest,
    }


def _compute_summary() -> dict[str, Any]:
    """Compute global aggregate stats across all endpoints."""
    endpoints = db.list_endpoints(db_path=DB_PATH)
    all_logs: list[dict[str, Any]] = []
    active_incidents: list[dict[str, Any]] = []
    endpoints_with_metrics: list[dict[str, Any]] = []

    for endpoint in endpoints:
        logs = db.get_endpoint_logs(endpoint["id"], limit=200, db_path=DB_PATH)
        all_logs.extend(logs)
        latest = logs[0] if logs else None
        metrics = summarize(logs)
        endpoints_with_metrics.append({"endpoint_id": endpoint["id"], "metrics": metrics, "latest": latest})

        # An "active incident" is an active endpoint whose most recent check failed.
        if endpoint.get("is_active") and latest is not None and not bool(latest.get("is_success")):
            active_incidents.append(
                {
                    "endpoint_id": endpoint["id"],
                    "name": endpoint["name"],
                    "url": endpoint["url"],
                    "status_code": latest.get("status_code"),
                    "error_message": latest.get("error_message"),
                    "checked_at": latest.get("checked_at"),
                }
            )

    overall = summarize(all_logs)
    # Avg p95 across endpoints that have a p95 value (simple mean of per-endpoint p95s).
    p95_values = [
        float(item["metrics"]["p95_ms"])
        for item in endpoints_with_metrics
        if item["metrics"]["p95_ms"] is not None
    ]
    avg_p95_ms = (sum(p95_values) / len(p95_values)) if p95_values else None

    return {
        "total_endpoints": len(endpoints),
        "active_endpoints": sum(1 for ep in endpoints if ep.get("is_active")),
        "total_checks": overall["total_checks"],
        "overall_uptime_percent": overall["uptime_percent"],
        "avg_p95_ms": avg_p95_ms,
        "active_incidents": active_incidents,
        "active_incident_count": len(active_incidents),
    }


# ---------------------------------------------------------------------------
# App + lifespan
# ---------------------------------------------------------------------------


poller_manager = PollingManager(db_path=DB_PATH)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize DB/seed data on startup and stop poller on shutdown."""
    db.init_db(DB_PATH)
    # Seed demo endpoints pointing at this local server's mock routes.
    base_url = os.environ.get("PULSECHECK_BASE_URL", "http://127.0.0.1:8000")
    db.seed_demo_endpoints(base_url=base_url, db_path=DB_PATH)
    yield
    await poller_manager.stop()


app = FastAPI(
    title="PulseCheck",
    description="Local-first API & Webhook Reliability Monitor",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Endpoint CRUD / monitoring API
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def serve_dashboard() -> FileResponse:
    """Serve the single-file dashboard UI."""
    if not INDEX_HTML.exists():
        raise HTTPException(status_code=404, detail="Dashboard not found. Expected web/index.html.")
    return FileResponse(INDEX_HTML)


@app.get("/api/health")
def health() -> dict[str, Any]:
    """Simple health check."""
    return {"ok": True, "poller": poller_manager.status()}


@app.get("/api/endpoints")
def api_list_endpoints() -> list[dict[str, Any]]:
    """List endpoints with computed metrics and latest check status."""
    endpoints = db.list_endpoints(db_path=DB_PATH)
    return [_endpoint_with_metrics(ep) for ep in endpoints]


@app.post("/api/endpoints", status_code=201)
def api_create_endpoint(payload: EndpointCreate) -> dict[str, Any]:
    """Create a new monitored endpoint."""
    created = db.create_endpoint(db_path=DB_PATH, **payload.model_dump())
    return _endpoint_with_metrics(created)


@app.patch("/api/endpoints/{endpoint_id}")
def api_update_endpoint(endpoint_id: int, payload: EndpointUpdate) -> dict[str, Any]:
    """Update an endpoint (toggle active/pause, change interval/retries, etc.)."""
    existing = db.get_endpoint(endpoint_id, db_path=DB_PATH)
    if existing is None:
        raise HTTPException(status_code=404, detail="Endpoint not found")

    updates = payload.model_dump(exclude_unset=True)
    updated = db.update_endpoint(endpoint_id, db_path=DB_PATH, **updates)
    if updated is None:
        raise HTTPException(status_code=404, detail="Endpoint not found")
    return _endpoint_with_metrics(updated)


@app.delete("/api/endpoints/{endpoint_id}")
def api_delete_endpoint(endpoint_id: int) -> dict[str, Any]:
    """Delete an endpoint and its logs."""
    deleted = db.delete_endpoint(endpoint_id, db_path=DB_PATH)
    if not deleted:
        raise HTTPException(status_code=404, detail="Endpoint not found")
    return {"deleted": True, "id": endpoint_id}


@app.post("/api/endpoints/{endpoint_id}/ping")
async def api_ping_endpoint(endpoint_id: int) -> dict[str, Any]:
    """Trigger an immediate probe for an endpoint and record the result."""
    endpoint = db.get_endpoint(endpoint_id, db_path=DB_PATH)
    if endpoint is None:
        raise HTTPException(status_code=404, detail="Endpoint not found")

    result = await probe_once(endpoint)
    log = db.insert_check_log(db_path=DB_PATH, **result)
    return {"endpoint": endpoint, "result": log}


@app.get("/api/endpoints/{endpoint_id}/logs")
def api_get_endpoint_logs(
    endpoint_id: int,
    limit: int = Query(default=100, ge=1, le=1000),
) -> dict[str, Any]:
    """Return recent check logs for an endpoint."""
    endpoint = db.get_endpoint(endpoint_id, db_path=DB_PATH)
    if endpoint is None:
        raise HTTPException(status_code=404, detail="Endpoint not found")
    logs = db.get_endpoint_logs(endpoint_id, limit=limit, db_path=DB_PATH)
    return {"endpoint_id": endpoint_id, "logs": logs, "count": len(logs)}


@app.get("/api/summary")
def api_summary() -> dict[str, Any]:
    """Global aggregate stats for the dashboard."""
    summary = _compute_summary()
    summary["poller"] = poller_manager.status()
    return summary


# ---------------------------------------------------------------------------
# Poller control
# ---------------------------------------------------------------------------


@app.get("/api/poller/status")
def api_poller_status() -> dict[str, Any]:
    """Return current poller status."""
    return poller_manager.status()


@app.post("/api/poller/start")
async def api_poller_start() -> dict[str, Any]:
    """Start the background polling loop."""
    await poller_manager.start()
    return poller_manager.status()


@app.post("/api/poller/stop")
async def api_poller_stop() -> dict[str, Any]:
    """Stop the background polling loop."""
    await poller_manager.stop()
    return poller_manager.status()


# ---------------------------------------------------------------------------
# Demo mock routes (local targets for out-of-the-box monitoring)
# ---------------------------------------------------------------------------


@app.get("/mock/fast")
async def mock_fast() -> dict[str, Any]:
    """Fast healthy endpoint (~15-40ms)."""
    delay = random.uniform(0.015, 0.04)
    await asyncio.sleep(delay)
    return {"ok": True, "mock": "fast", "delay_ms": round(delay * 1000, 2)}


@app.get("/mock/slow")
async def mock_slow() -> dict[str, Any]:
    """Healthy but slow endpoint (250-700ms latency spike)."""
    delay = random.uniform(0.25, 0.7)
    await asyncio.sleep(delay)
    return {"ok": True, "mock": "slow", "delay_ms": round(delay * 1000, 2)}


@app.get("/mock/flaky")
async def mock_flaky() -> dict[str, Any]:
    """Flaky endpoint: returns 503 ~40% of the time to exercise retries."""
    delay = random.uniform(0.02, 0.08)
    await asyncio.sleep(delay)
    if random.random() < 0.4:
        raise HTTPException(status_code=503, detail="Transient upstream failure (mock/flaky)")
    return {"ok": True, "mock": "flaky", "delay_ms": round(delay * 1000, 2)}


@app.get("/mock/down")
async def mock_down() -> dict[str, Any]:
    """Always-down endpoint (returns 500) to demonstrate failures/incidents."""
    await asyncio.sleep(random.uniform(0.01, 0.05))
    raise HTTPException(status_code=500, detail="Service unavailable (mock/down)")
