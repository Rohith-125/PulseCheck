"""Unit tests for pulsecheck.core.poller.

These tests use httpx.MockTransport and an injected sleep function so they run
fast and make no real network calls.
"""

from __future__ import annotations

import httpx
import pytest

from pulsecheck.core.poller import probe_once


def _make_endpoint(**overrides: object) -> dict[str, object]:
    """Build a minimal endpoint mapping for probe_once."""
    base: dict[str, object] = {
        "id": 1,
        "name": "Test endpoint",
        "url": "https://example.test/health",
        "method": "GET",
        "timeout_seconds": 2.0,
        "max_retries": 0,
    }
    base.update(overrides)
    return base


async def _no_sleep(_seconds: float) -> None:
    """Sleep stub that does nothing (keeps tests fast)."""
    return None


class SleepRecorder:
    """Records backoff sleep calls."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


@pytest.mark.asyncio
async def test_probe_once_immediate_success() -> None:
    """A 200 response on the first attempt should succeed with attempts=1."""
    endpoint = _make_endpoint(max_retries=2)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == "https://example.test/health"
        return httpx.Response(200, json={"ok": True})

    sleep = SleepRecorder()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_once(endpoint, client=client, sleep=sleep)

    assert result["endpoint_id"] == 1
    assert result["is_success"] is True
    assert result["status_code"] == 200
    assert result["attempts"] == 1
    assert result["error_message"] is None
    assert isinstance(result["latency_ms"], float)
    assert result["latency_ms"] >= 0
    assert sleep.delays == []


@pytest.mark.asyncio
async def test_probe_once_retries_on_503_then_succeeds() -> None:
    """A transient 503 followed by 200 should retry and report success."""
    endpoint = _make_endpoint(max_retries=2)
    calls = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503, json={"error": "temporary"})
        return httpx.Response(200, json={"ok": True})

    sleep = SleepRecorder()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_once(endpoint, client=client, sleep=sleep, backoff_base=0.3)

    assert calls["count"] == 2
    assert result["is_success"] is True
    assert result["status_code"] == 200
    assert result["attempts"] == 2
    assert result["error_message"] is None
    # One retry => one backoff delay (base * 2^0 = 0.3s)
    assert sleep.delays == [0.3]


@pytest.mark.asyncio
async def test_probe_once_exhausts_retries_on_repeated_500() -> None:
    """Repeated 5xx responses should exhaust retries and report failure."""
    endpoint = _make_endpoint(max_retries=2)
    calls = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(500, text="internal error")

    sleep = SleepRecorder()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_once(endpoint, client=client, sleep=sleep, backoff_base=0.3)

    # max_retries=2 => total attempts = 3
    assert calls["count"] == 3
    assert result["is_success"] is False
    assert result["status_code"] == 500
    assert result["attempts"] == 3
    assert result["error_message"] == "HTTP 500"
    assert isinstance(result["latency_ms"], float)
    # Exponential backoff: 0.3 (after 1st), 0.6 (after 2nd); no sleep after final attempt
    assert sleep.delays == [0.3, 0.6]


@pytest.mark.asyncio
async def test_probe_once_timeout_is_retried_then_fails() -> None:
    """Timeouts should be treated as retryable failures."""
    endpoint = _make_endpoint(max_retries=1, timeout_seconds=0.5)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise httpx.ReadTimeout("timed out", request=request)

    sleep = SleepRecorder()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_once(endpoint, client=client, sleep=sleep, backoff_base=0.3)

    # max_retries=1 => 2 attempts total
    assert calls["count"] == 2
    assert result["is_success"] is False
    assert result["status_code"] is None
    assert result["attempts"] == 2
    assert result["error_message"] is not None
    assert "Timeout" in result["error_message"]
    assert result["latency_ms"] is not None
    assert sleep.delays == [0.3]


@pytest.mark.asyncio
async def test_probe_once_timeout_then_success() -> None:
    """A timeout followed by a successful response should succeed."""
    endpoint = _make_endpoint(max_retries=2)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ConnectTimeout("connect timeout", request=request)
        return httpx.Response(200, json={"ok": True})

    sleep = SleepRecorder()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_once(endpoint, client=client, sleep=sleep, backoff_base=0.3)

    assert calls["count"] == 2
    assert result["is_success"] is True
    assert result["status_code"] == 200
    assert result["attempts"] == 2
    assert result["error_message"] is None
    assert sleep.delays == [0.3]


@pytest.mark.asyncio
async def test_probe_once_non_retryable_4xx_does_not_retry() -> None:
    """A 404 is a terminal failure and should not be retried."""
    endpoint = _make_endpoint(max_retries=3)
    calls = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(404, json={"error": "not found"})

    sleep = SleepRecorder()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_once(endpoint, client=client, sleep=sleep)

    assert calls["count"] == 1
    assert result["is_success"] is False
    assert result["status_code"] == 404
    assert result["attempts"] == 1
    assert result["error_message"] == "HTTP 404"
    assert sleep.delays == []


@pytest.mark.asyncio
async def test_probe_once_uses_configured_method_and_url() -> None:
    """probe_once should honor the endpoint's method and URL."""
    endpoint = _make_endpoint(
        url="https://api.example.test/webhook",
        method="POST",
        max_retries=0,
    )
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(204)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_once(endpoint, client=client, sleep=_no_sleep)

    assert seen == {"method": "POST", "url": "https://api.example.test/webhook"}
    assert result["is_success"] is True
    assert result["status_code"] == 204
    assert result["attempts"] == 1
