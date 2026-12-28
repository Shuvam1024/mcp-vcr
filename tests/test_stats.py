import math

import pytest

from mcp_vcr.stats import mean, pct_change, percentile


def test_percentile_matches_linear_interpolation() -> None:
    data = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert percentile(data, 50) == 3.0
    assert percentile(data, 95) == pytest.approx(4.8)
    assert percentile(data, 0) == 1.0 and percentile(data, 100) == 5.0
    assert percentile([], 50) == 0.0 and percentile([7.0], 95) == 7.0
    with pytest.raises(ValueError):
        percentile(data, 101)


def test_mean_and_pct_change() -> None:
    assert mean([]) == 0.0 and mean([1, 3]) == 2.0
    assert pct_change(100, 125) == 25.0
    assert pct_change(0, 0) == 0.0 and math.isinf(pct_change(0, 1))
