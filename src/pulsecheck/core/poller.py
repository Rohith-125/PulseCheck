"""Async endpoint probing and background polling for PulseCheck.

This module handles HTTP checks (via httpx), retry/backoff policy, and a small
polling manager. It records results through `core.db` but contains no FastAPI
imports.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Mapping

import httpx

from pulsecheck.core import db

# Type for an async sleep function (injectable for tests).
SleepFn = Callable[[float], Awaitable[None]]


def _is_retryable_status(status_code: int) -> bool:
    """Return True for HTTP status codes that should trigger a retry (5xx)."""
    return 500 <= status_code <= 599


def _compute_backoff_delay(attempt_index: int, *, base_delay: float = 0.3) -> float:
    """Compute exponential backoff delay in seconds.

    Args:
        attempt_index: Zero-based retry index (0 for the delay before the 2nd try).
        base_delay: Base delay in seconds.

    Returns:
        Delay in seconds (base_delay * 2**attempt_index).
    """
    return base_delay * (2**attempt_index)


async def probe_once(
    endpoint: Mapping[str, Any],
    *,
    client: httpx.AsyncClient | None = None,
    transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
    sleep: SleepFn = asyncio.sleep,
    backoff_base: float = 0.3,
) -> dict[str, Any]:
    """Probe an endpoint once, retrying transient failures with exponential backoff.

    Retries are attempted on timeouts, connection/network errors, and HTTP 5xx
    responses, up to ``endpoint["max_retries"]`` retries (so total attempts are
    ``max_retries + 1``).

    Args:
        endpoint: Mapping with at least `id`, `url`, `method`, `timeout_seconds`,
            and `max_retries`.
        client: Optional shared httpx.AsyncClient. If not provided, a temporary
            client is created for this probe.
        transport: Optional httpx transport (useful for tests with MockTransport).
        sleep: Async sleep function used for backoff (injectable for tests).
        backoff_base: Base delay (seconds) for exponential backoff.

    Returns:
        A dict suitable for `db.insert_check_log(...)` (also includes endpoint_id):
            endpoint_id, status_code, latency_ms, is_success, attempts, error_message
    """
    endpoint_id = int(endpoint["id"])
    url = str(endpoint["url"])
    method = str(endpoint.get("method", "GET")).upper()
    timeout_seconds = float(endpoint.get("timeout_seconds", 10.0))
    max_retries = max(0, int(endpoint.get("max_retries", 0)))
    total_attempts_allowed = max_retries + 1

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(transport=transport, follow_redirects=True)

    assert client is not None
    last_status_code: int | None = None
    last_latency_ms: float | None = None
    last_error: str | None = None
    attempts = 0

    try:
        for attempt_number in range(1, total_attempts_allowed + 1):
            attempts = attempt_number
            start = time.perf_counter()
            try:
                response = await client.request(method, url, timeout=timeout_seconds)
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                last_latency_ms = elapsed_ms
                last_status_code = response.status_code

                if 200 <= response.status_code < 400:
                    return {
                        "endpoint_id": endpoint_id,
                        "status_code": response.status_code,
                        "latency_ms": round(elapsed_ms, 3),
                        "is_success": True,
                        "attempts": attempts,
                        "error_message": None,
                    }

                # Non-success HTTP response.
                if _is_retryable_status(response.status_code):
                    last_error = f"HTTP {response.status_code}"
                else:
                    # 4xx (and other non-2xx/3xx) are treated as a terminal failure.
                    return {
                        "endpoint_id": endpoint_id,
                        "status_code": response.status_code,
                        "latency_ms": round(elapsed_ms, 3),
                        "is_success": False,
                        "attempts": attempts,
                        "error_message": f"HTTP {response.status_code}",
                    }

            except httpx.TimeoutException as exc:
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                last_latency_ms = elapsed_ms
                last_status_code = None
                last_error = f"Timeout: {exc.__class__.__name__}"
            except httpx.RequestError as exc:
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                last_latency_ms = elapsed_ms
                last_status_code = None
                last_error = f"Request error: {exc.__class__.__name__}"

            # If we get here, the attempt failed in a retryable way.
            retries_used = attempt_number - 1
            if retries_used < max_retries:
                delay = _compute_backoff_delay(retries_used, base_delay=backoff_base)
                await sleep(delay)
            # else: loop ends and we return failure below

        return {
            "endpoint_id": endpoint_id,
            "status_code": last_status_code,
            "latency_ms": round(last_latency_ms, 3) if last_latency_ms is not None else None,
            "is_success": False,
            "attempts": attempts,
            "error_message": last_error or "Check failed",
        }
    finally:
        if owns_client:
            await client.aclose()


async def probe_and_record(
    endpoint: Mapping[str, Any],
    *,
    db_path: str | None = None,
    client: httpx.AsyncClient | None = None,
    sleep: SleepFn = asyncio.sleep,
    backoff_base: float = 0.3,
) -> dict[str, Any]:
    """Probe an endpoint and persist the result to the database.

    Returns the inserted check log row.
    """
    result = await probe_once(
        endpoint,
        client=client,
        sleep=sleep,
        backoff_base=backoff_base,
    )
    return db.insert_check_log(db_path=db_path, **result)


class PollingManager:
    """Lightweight background polling manager.

    The manager runs a supervisor loop that syncs active endpoints from the DB
    and manages one polling task per active endpoint. This keeps the scheduler
    simple while responding to endpoint add/pause/delete changes.
    """

    def __init__(
        self,
        *,
        db_path: str | None = None,
        sync_interval_seconds: float = 2.0,
        backoff_base: float = 0.3,
    ) -> None:
        self.db_path = db_path
        self.sync_interval_seconds = sync_interval_seconds
        self.backoff_base = backoff_base
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._supervisor_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._running = False
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._running

    def status(self) -> dict[str, Any]:
        """Return a small status snapshot for the API/UI."""
        return {
            "running": self._running,
            "active_tasks": len(self._tasks),
            "sync_interval_seconds": self.sync_interval_seconds,
        }

    async def start(self) -> None:
        """Start the polling supervisor (idempotent)."""
        async with self._lock:
            if self._running:
                return
            self._stop_event = asyncio.Event()
            self._client = httpx.AsyncClient(follow_redirects=True)
            self._running = True
            self._supervisor_task = asyncio.create_task(self._supervisor_loop(), name="pulsecheck-poller-supervisor")

    async def stop(self) -> None:
        """Stop all polling tasks cleanly (idempotent)."""
        async with self._lock:
            if not self._running:
                return
            self._running = False
            self._stop_event.set()

            supervisor = self._supervisor_task
            self._supervisor_task = None
            if supervisor is not None:
                supervisor.cancel()
                try:
                    await supervisor
                except asyncio.CancelledError:
                    pass

            tasks = list(self._tasks.values())
            self._tasks.clear()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            if self._client is not None:
                await self._client.aclose()
                self._client = None

    async def _supervisor_loop(self) -> None:
        """Periodically sync endpoint tasks with the DB."""
        try:
            while not self._stop_event.is_set():
                await self._sync_tasks()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.sync_interval_seconds)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            # Normal shutdown path.
            raise

    async def _sync_tasks(self) -> None:
        """Start/stop per-endpoint tasks to match active endpoints in DB."""
        endpoints = db.list_endpoints(active_only=True, db_path=self.db_path)
        active_ids = {int(ep["id"]) for ep in endpoints}

        # Stop tasks for endpoints that are no longer active.
        for endpoint_id in list(self._tasks.keys()):
            if endpoint_id not in active_ids:
                task = self._tasks.pop(endpoint_id)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    # Task already logged/handled its own errors; ignore on shutdown.
                    pass

        # Start tasks for newly active endpoints.
        for endpoint_id in active_ids:
            task = self._tasks.get(endpoint_id)
            if task is None or task.done():
                self._tasks[endpoint_id] = asyncio.create_task(
                    self._endpoint_loop(endpoint_id),
                    name=f"pulsecheck-endpoint-{endpoint_id}",
                )

    async def _endpoint_loop(self, endpoint_id: int) -> None:
        """Poll a single endpoint on its configured interval until stopped/removed."""
        try:
            # Small stagger to avoid a thundering herd on startup.
            await asyncio.sleep(0.05)
            while not self._stop_event.is_set():
                endpoint = db.get_endpoint(endpoint_id, db_path=self.db_path)
                if endpoint is None or not endpoint.get("is_active"):
                    return

                await self._probe_and_record_safe(endpoint)

                # Re-read interval in case it changed.
                endpoint = db.get_endpoint(endpoint_id, db_path=self.db_path)
                if endpoint is None or not endpoint.get("is_active"):
                    return
                interval = max(1, int(endpoint.get("interval_seconds", 60)))

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    # Timeout means it's time for the next poll.
                    pass
        except asyncio.CancelledError:
            return

    async def _probe_and_record_safe(self, endpoint: Mapping[str, Any]) -> None:
        """Probe and record, swallowing unexpected errors to keep the loop alive."""
        try:
            result = await probe_once(
                endpoint,
                client=self._client,
                sleep=asyncio.sleep,
                backoff_base=self.backoff_base,
            )
            db.insert_check_log(db_path=self.db_path, **result)
        except Exception:
            # Last-resort safety: never crash the polling loop.
            try:
                db.insert_check_log(
                    db_path=self.db_path,
                    endpoint_id=int(endpoint["id"]),
                    status_code=None,
                    latency_ms=None,
                    is_success=False,
                    attempts=1,
                    error_message="Internal poller error",
                )
            except Exception:
                # If DB is unavailable, there is nothing more to do here.
                return
