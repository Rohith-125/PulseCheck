"""Unit tests for pulsecheck.core.metrics.

These tests cover the pure metric functions. No DB, no network, no FastAPI.
"""

from __future__ import annotations

import math

import pytest

from pulsecheck.core.metrics import (
    avg_latency_ms,
    p50_ms,
    p95_ms,
    p99_ms,
    summarize,
    uptime_percent,
)


def _log(is_success: bool | int, latency_ms: float | int | None, **extra: object) -> dict[str, object]:
    """Helper to build a check-log dict."""
    return {"is_success": is_success, "latency_ms": latency_ms, **extra}


# ---------------------------------------------------------------------------
# uptime_percent
# ---------------------------------------------------------------------------


def test_uptime_percent_empty_list_returns_none() -> None:
    assert uptime_percent([]) is None


def test_uptime_percent_single_success() -> None:
    assert uptime_percent([_log(True, 120)]) == 100.0


def test_uptime_percent_single_failure() -> None:
    assert uptime_percent([_log(False, None)]) == 0.0


def test_uptime_percent_mixed() -> None:
    logs = [
        _log(True, 100),
        _log(False, 500),
        _log(True, 120),
        _log(True, 90),
    ]
    assert uptime_percent(logs) == 75.0


def test_uptime_percent_accepts_int_flags() -> None:
    # SQLite stores booleans as 0/1.
    logs = [_log(1, 10), _log(0, 20), _log(1, 30)]
    assert uptime_percent(logs) == pytest.approx(66.666666, rel=1e-4)


def test_uptime_percent_all_failures() -> None:
    logs = [_log(False, None), _log(False, None)]
    assert uptime_percent(logs) == 0.0


# ---------------------------------------------------------------------------
# avg_latency_ms
# ---------------------------------------------------------------------------


def test_avg_latency_empty_list_returns_none() -> None:
    assert avg_latency_ms([]) is None


def test_avg_latency_single_item() -> None:
    assert avg_latency_ms([_log(True, 123.5)]) == 123.5


def test_avg_latency_multiple_items() -> None:
    logs = [_log(True, 100), _log(True, 200), _log(True, 300)]
    assert avg_latency_ms(logs) == 200.0


def test_avg_latency_ignores_none_latencies() -> None:
    # Failed checks may not have a meaningful latency.
    logs = [_log(True, 100), _log(False, None), _log(True, 300)]
    assert avg_latency_ms(logs) == 200.0


def test_avg_latency_all_none_returns_none() -> None:
    logs = [_log(False, None), _log(False, None)]
    assert avg_latency_ms(logs) is None


def test_avg_latency_ignores_missing_latency_key() -> None:
    logs = [{"is_success": True, "latency_ms": 100}, {"is_success": False}]
    assert avg_latency_ms(logs) == 100.0


def test_avg_latency_ignores_bool_latency() -> None:
    # bool is a subclass of int in Python; we should not treat it as a latency.
    logs = [_log(True, True), _log(True, 100)]
    assert avg_latency_ms(logs) == 100.0


# ---------------------------------------------------------------------------
# Percentiles (p50/p95/p99)
# ---------------------------------------------------------------------------


def test_percentiles_empty_list_return_none() -> None:
    assert p50_ms([]) is None
    assert p95_ms([]) is None
    assert p99_ms([]) is None


def test_percentiles_single_item_returns_that_value() -> None:
    logs = [_log(True, 42)]
    assert p50_ms(logs) == 42.0
    assert p95_ms(logs) == 42.0
    assert p99_ms(logs) == 42.0


def test_p50_even_number_of_items() -> None:
    # Sorted latencies: [10, 20, 30, 40]
    # p50 rank = 0.5 * (4-1) = 1.5 -> interpolate between 20 and 30 => 25
    logs = [_log(True, 40), _log(True, 10), _log(True, 30), _log(True, 20)]
    assert p50_ms(logs) == 25.0


def test_p50_odd_number_of_items() -> None:
    # Sorted latencies: [10, 20, 30, 40, 50], median is 30
    logs = [_log(True, v) for v in [50, 10, 30, 20, 40]]
    assert p50_ms(logs) == 30.0


def test_p95_interpolation() -> None:
    # 20 values: 1..20
    # rank = 0.95 * (20 - 1) = 18.05
    # lower index 18 -> value 19, upper index 19 -> value 20
    # result = 19 + (20-19)*0.05 = 19.05
    logs = [_log(True, v) for v in range(1, 21)]
    assert p95_ms(logs) == pytest.approx(19.05)


def test_p99_interpolation() -> None:
    # 100 values: 1..100
    # rank = 0.99 * (99) = 98.01
    # lower index 98 -> value 99, upper 99 -> value 100
    # result = 99 + (100-99)*0.01 = 99.01
    logs = [_log(True, v) for v in range(1, 101)]
    assert p99_ms(logs) == pytest.approx(99.01)


def test_percentiles_ignore_none_latencies() -> None:
    logs = [_log(True, 100), _log(False, None), _log(True, 200), _log(False, None)]
    # Only [100, 200] considered: p50 = 150
    assert p50_ms(logs) == 150.0
    assert p95_ms(logs) == pytest.approx(195.0)
    assert p99_ms(logs) == pytest.approx(199.0)


def test_percentiles_all_none_latencies_return_none() -> None:
    logs = [_log(False, None), _log(False, None)]
    assert p50_ms(logs) is None
    assert p95_ms(logs) is None
    assert p99_ms(logs) is None


def test_percentiles_with_unsorted_input() -> None:
    logs = [_log(True, v) for v in [500, 100, 300, 200, 400]]
    assert p50_ms(logs) == 300.0


def test_percentiles_with_float_latencies() -> None:
    logs = [_log(True, 10.5), _log(True, 20.0), _log(True, 30.25)]
    assert p50_ms(logs) == 20.0
    assert avg_latency_ms(logs) == pytest.approx((10.5 + 20.0 + 30.25) / 3)


def test_percentiles_identical_values() -> None:
    logs = [_log(True, 50) for _ in range(10)]
    assert p50_ms(logs) == 50.0
    assert p95_ms(logs) == 50.0
    assert p99_ms(logs) == 50.0


# ---------------------------------------------------------------------------
# summarize
# ---------------------------------------------------------------------------


def test_summarize_empty_list() -> None:
    result = summarize([])
    assert result == {
        "total_checks": 0,
        "uptime_percent": None,
        "avg_latency_ms": None,
        "p50_ms": None,
        "p95_ms": None,
        "p99_ms": None,
    }


def test_summarize_single_item() -> None:
    result = summarize([_log(True, 87)])
    assert result["total_checks"] == 1
    assert result["uptime_percent"] == 100.0
    assert result["avg_latency_ms"] == 87.0
    assert result["p50_ms"] == 87.0
    assert result["p95_ms"] == 87.0
    assert result["p99_ms"] == 87.0


def test_summarize_mixed_logs() -> None:
    logs = [
        _log(True, 100),
        _log(True, 200),
        _log(False, None),  # failure with no latency
        _log(True, 300),
        _log(True, 400),
    ]
    result = summarize(logs)

    assert result["total_checks"] == 5
    assert result["uptime_percent"] == 80.0
    # latency metrics consider only the 4 numeric latencies
    assert result["avg_latency_ms"] == pytest.approx(250.0)
    assert result["p50_ms"] == pytest.approx(250.0)
    # sorted latencies [100,200,300,400], rank for p95 = 0.95*3 = 2.85
    # value = 300 + (400-300)*0.85 = 385
    assert result["p95_ms"] == pytest.approx(385.0)
    # rank for p99 = 0.99*3 = 2.97 -> 300 + 100*0.97 = 397
    assert result["p99_ms"] == pytest.approx(397.0)


def test_summarize_does_not_mutate_input() -> None:
    logs = [_log(True, 300), _log(True, 100), _log(True, 200)]
    original = list(logs)
    _ = summarize(logs)
    assert logs == original


def test_summarize_with_extra_fields() -> None:
    # Real logs will have more fields; metrics should ignore them.
    logs = [
        {
            "id": 1,
            "endpoint_id": 10,
            "status_code": 200,
            "latency_ms": 150.0,
            "is_success": 1,
            "attempts": 1,
            "error_message": None,
            "checked_at": "2026-01-01T00:00:00Z",
        },
        {
            "id": 2,
            "endpoint_id": 10,
            "status_code": 500,
            "latency_ms": 300.0,
            "is_success": 0,
            "attempts": 2,
            "error_message": "server error",
            "checked_at": "2026-01-01T00:01:00Z",
        },
    ]
    result = summarize(logs)
    assert result["total_checks"] == 2
    assert result["uptime_percent"] == 50.0
    assert result["avg_latency_ms"] == 225.0


def test_percentile_values_are_floats() -> None:
    # Ensure we return floats consistently (not ints) for numeric stability/consistency.
    logs = [_log(True, 10), _log(True, 20)]
    result = summarize(logs)
    for key in ("avg_latency_ms", "p50_ms", "p95_ms", "p99_ms"):
        value = result[key]
        assert isinstance(value, float)
        assert math.isfinite(value)
