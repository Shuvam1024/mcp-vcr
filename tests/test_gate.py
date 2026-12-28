from pathlib import Path
from typing import Any

import pytest

from mcp_vcr.cassette import Cassette
from mcp_vcr.diff import Aggregate, DiffResult, NewError, SchemaChange, ShapeDrift, diff_cassettes
from mcp_vcr.gate import GateCheck, GateConfig, GateConfigError, GateResult, evaluate


def clean(**kw: Any) -> DiffResult:
    d = DiffResult("b", "c")
    d.p50_ms = Aggregate(10, 10)
    d.p95_ms = Aggregate(20, 20)
    d.mean_response_bytes = Aggregate(100, 100)
    for k, v in kw.items():
        setattr(d, k, v)
    return d


def check(result: GateResult, name: str) -> GateCheck:
    return next(c for c in result.checks if c.name == name)


def test_clean_diff_passes() -> None:
    result = evaluate(clean())
    assert result.passed and result.exit_code == 0 and len(result.checks) == 6


def test_breaking_schema_fails_unless_disabled() -> None:
    d = clean(schema_changes=[SchemaChange("tool_removed", "t", "gone", True)])
    assert evaluate(d).exit_code == 1
    assert evaluate(d, GateConfig(fail_on_breaking_schema=False)).passed


def test_non_breaking_schema_passes() -> None:
    assert evaluate(clean(schema_changes=[SchemaChange("tool_added", "t", "new", False)])).passed


def test_new_errors_and_shape_drift() -> None:
    d = clean(
        new_errors=[NewError("tools/call:t", "boom", 1)],
        shape_drift=[ShapeDrift("e", ["$.x: num"], [], [])],
    )
    result = evaluate(d)
    assert [c.name for c in result.failures] == ["new_errors"]
    assert not evaluate(d, GateConfig(fail_on_new_errors=False, fail_on_shape_drift=True)).passed


@pytest.mark.parametrize(
    ("cand", "passed"), [(24.0, True), (25.0, True), (30.0, False), (40.0, False)]
)
def test_p95_threshold(cand: float, passed: bool) -> None:
    result = evaluate(clean(p95_ms=Aggregate(20, cand)))
    assert check(result, "p95_latency").passed is passed


def test_noise_floor_ignores_tiny_latencies() -> None:
    result = evaluate(clean(p95_ms=Aggregate(0.1, 0.5)))
    assert result.passed and "noise floor" in check(result, "p95_latency").detail


def test_payload_growth_and_disabling() -> None:
    d = clean(mean_response_bytes=Aggregate(100, 200))
    assert not evaluate(d).passed
    assert evaluate(d, GateConfig(max_payload_growth_pct=None)).passed
    assert not evaluate(
        clean(p50_ms=Aggregate(10, 20)), GateConfig(max_p50_regression_pct=10)
    ).passed


def test_config_load_and_override(tmp_path: Path) -> None:
    (tmp_path / "g.yaml").write_text(
        "gate:\n  max_p95_regression_pct: 5\n  fail_on_shape_drift: true\n"
    )
    cfg = GateConfig.load(tmp_path / "g.yaml").override(
        max_payload_growth_pct=10, fail_on_new_errors=None
    )
    assert (
        cfg.max_p95_regression_pct == 5
        and cfg.fail_on_shape_drift
        and cfg.max_payload_growth_pct == 10
    )
    assert cfg.fail_on_new_errors is True
    with pytest.raises(GateConfigError):
        GateConfig.from_dict({"max_p99": 1})


def test_real_v1_vs_v2_fails_gate(recorded_v1: Path, recorded_v2: Path) -> None:
    result = evaluate(diff_cassettes(Cassette.load(recorded_v1), Cassette.load(recorded_v2)))
    assert not result.passed
    assert {"breaking_schema_changes", "new_errors"} <= {c.name for c in result.failures}
