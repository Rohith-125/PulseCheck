"""Pure metric computations for PulseCheck check logs.

This module contains **no I/O, no DB access, and no web/framework imports**.
Functions accept plain Python data (lists of mappings/dicts) so they are easy
to unit test and reuse from the API layer.

Expected check-log shape (keys used by this module):
    - is_success: bool | int (1/0) indicating whether the check succeeded
    - latency_ms: float | int | None latency in milliseconds (may be None on failure)

Latency-based metrics (avg/p50/p95/p99) consider only entries with a numeric
`latency_ms` value. This keeps failed checks without a measured latency from
distorting latency stats while still counting them in uptime.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

# A check log is treated as a mapping so callers can pass dicts, sqlite3.Row-like
# objects, or simple dataclass-asdict() results.
CheckLog = Mapping[str, Any]


def _coerce_bool(value: Any) -> bool:
    """Coerce a truthy/falsy check-log success value to bool.

    Accepts booleans and ints (SQLite stores booleans as 0/1).
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


def _latencies_ms(logs: Sequence[CheckLog]) -> list[float]:
    """Extract numeric latency values from logs, preserving only valid numbers."""
    values: list[float] = []
    for log in logs:
        latency = log.get("latency_ms")
        if isinstance(latency, bool):
            # bool is a subclass of int; treat as invalid latency input.
            continue
        if isinstance(latency, (int, float)):
            values.append(float(latency))
    return values


def _percentile(sorted_values: Sequence[float], percentile: float) -> float:
    """Compute a percentile using linear interpolation.

    Args:
        sorted_values: Values sorted in ascending order. Must not be empty.
        percentile: Percentile to compute in the range [0, 100].

    Returns:
        The interpolated percentile value.

    Notes:
        Uses the common linear interpolation method:
            rank = (p / 100) * (n - 1)
        where n is the number of values and rank is a zero-based index.
        For n == 1, this returns the single value for any percentile.
    """
    if not sorted_values:
        raise ValueError("percentile requires at least one value")
    if percentile < 0 or percentile > 100:
        raise ValueError("percentile must be between 0 and 100")

    n = len(sorted_values)
    if n == 1:
        return float(sorted_values[0])

    rank = (percentile / 100.0) * (n - 1)
    lower_index = int(rank)
    upper_index = min(lower_index + 1, n - 1)
    weight = rank - lower_index

    lower = sorted_values[lower_index]
    upper = sorted_values[upper_index]
    return lower + (upper - lower) * weight


def uptime_percent(logs: Sequence[CheckLog]) -> float | None:
    """Return the percentage of successful checks.

    Args:
        logs: Sequence of check log mappings.

    Returns:
        Uptime as a percentage in [0.0, 100.0], or None if there are no logs.
    """
    if not logs:
        return None

    successes = sum(1 for log in logs if _coerce_bool(log.get("is_success", False)))
    return (successes / len(logs)) * 100.0


def avg_latency_ms(logs: Sequence[CheckLog]) -> float | None:
    """Return the average latency in milliseconds.

    Only logs with a numeric `latency_ms` are included.

    Returns:
        Average latency in ms, or None if no numeric latency values exist.
    """
    latencies = _latencies_ms(logs)
    if not latencies:
        return None
    return sum(latencies) / len(latencies)


def p50_ms(logs: Sequence[CheckLog]) -> float | None:
    """Return the p50 (median) latency in milliseconds.

    Only logs with a numeric `latency_ms` are included.
    Returns None if no numeric latency values exist.
    """
    latencies = sorted(_latencies_ms(logs))
    if not latencies:
        return None
    return _percentile(latencies, 50)


def p95_ms(logs: Sequence[CheckLog]) -> float | None:
    """Return the p95 latency in milliseconds.

    Only logs with a numeric `latency_ms` are included.
    Returns None if no numeric latency values exist.
    """
    latencies = sorted(_latencies_ms(logs))
    if not latencies:
        return None
    return _percentile(latencies, 95)


def p99_ms(logs: Sequence[CheckLog]) -> float | None:
    """Return the p99 latency in milliseconds.

    Only logs with a numeric `latency_ms` are included.
    Returns None if no numeric latency values exist.
    """
    latencies = sorted(_latencies_ms(logs))
    if not latencies:
        return None
    return _percentile(latencies, 99)


def summarize(logs: Sequence[CheckLog]) -> dict[str, float | int | None]:
    """Compute a standard metrics summary for a set of check logs.

    Returns a dict with keys:
        - total_checks: number of logs considered
        - uptime_percent: success rate percentage, or None when no logs
        - avg_latency_ms: mean latency over logs with numeric latency
        - p50_ms / p95_ms / p99_ms: latency percentiles (numeric latencies only)

    This is a convenience wrapper; individual metric functions remain the
    source of truth and can be used independently.
    """
    latencies = sorted(_latencies_ms(logs))
    return {
        "total_checks": len(logs),
        "uptime_percent": uptime_percent(logs),
        "avg_latency_ms": (sum(latencies) / len(latencies)) if latencies else None,
        "p50_ms": _percentile(latencies, 50) if latencies else None,
        "p95_ms": _percentile(latencies, 95) if latencies else None,
        "p99_ms": _percentile(latencies, 99) if latencies else None,
    }
