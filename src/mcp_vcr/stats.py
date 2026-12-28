"""Small, dependency-free statistics helpers."""

from __future__ import annotations

from collections.abc import Sequence


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (same definition as numpy's default).

    Returns 0.0 for an empty sequence so callers can report empty sessions safely.
    """
    if not 0 <= pct <= 100:
        raise ValueError("pct must be within [0, 100]")
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * pct / 100.0
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def mean(values: Sequence[float]) -> float:
    return float(sum(values) / len(values)) if values else 0.0


def pct_change(before: float, after: float) -> float:
    """Percentage change from before to after; 0 when both are zero."""
    if before == 0:
        return 0.0 if after == 0 else float("inf")
    return (after - before) / before * 100.0
