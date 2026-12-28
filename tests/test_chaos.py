import json
from pathlib import Path

import pytest

from mcp_vcr.chaos import (
    ChaosConfigError,
    ChaosEngine,
    ChaosProfile,
    CorruptionSpec,
    ErrorRule,
    LatencySpec,
    RateLimitSpec,
    TimeoutSpec,
    parse_error_flag,
    parse_latency,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "chaos-profile.yaml"


def req(i: int, name: str = "t", method: str = "tools/call") -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": i, "method": method, "params": {"name": name, "arguments": {}}}


def ok(i: int) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": i, "result": {"content": [{"type": "text", "text": "hi"}]}}


def run(profile: ChaosProfile, n: int = 200) -> ChaosEngine:
    engine = ChaosEngine(profile)
    for i in range(n):
        engine.apply(req(i), ok(i))
    return engine


def test_no_faults_by_default() -> None:
    engine = run(ChaosProfile())
    assert engine.report.events == [] and engine.report.calls == 200


def test_same_seed_same_report() -> None:
    profile = ChaosProfile.load(EXAMPLE)
    a = run(profile).report.to_dict()
    b = run(ChaosProfile.load(EXAMPLE)).report.to_dict()
    assert a == b and a["counts"]


def test_different_seed_different_faults() -> None:
    p1 = ChaosProfile(seed=1, errors=[ErrorRule(rate=0.3)])
    p2 = ChaosProfile(seed=2, errors=[ErrorRule(rate=0.3)])
    calls = lambda e: [ev.call for ev in e.report.events]  # noqa: E731
    assert calls(run(p1)) != calls(run(p2))


def test_error_rate_is_roughly_honoured() -> None:
    engine = run(ChaosProfile(seed=3, errors=[ErrorRule(code=-32603, rate=0.2)]), n=2000)
    assert 300 < engine.report.counts()["error"] < 500


def test_error_rule_filters_by_tool_and_method() -> None:
    rule = ErrorRule(code=-32029, rate=1.0, tools=["search"])
    engine = ChaosEngine(ChaosProfile(errors=[rule]))
    assert engine.apply(req(1, "search"), ok(1)).response["error"]["code"] == -32029  # type: ignore[index]
    assert "result" in engine.apply(req(2, "other"), ok(2)).response  # type: ignore[operator]
    assert ErrorRule(rate=1, methods=["tools/list"]).applies(req(1)) is False


def test_adding_a_rule_does_not_shift_latency_draws() -> None:
    base = ChaosProfile(seed=5, latency=LatencySpec("uniform", min_ms=1, max_ms=100))
    extra = ChaosProfile(
        seed=5, latency=LatencySpec("uniform", min_ms=1, max_ms=100), errors=[ErrorRule(rate=0.5)]
    )
    delays = lambda e: [d for d in (e.apply(req(i), ok(i)).delay_ms for i in range(50))]  # noqa: E731
    assert delays(ChaosEngine(base)) == delays(ChaosEngine(extra))


@pytest.mark.parametrize(
    ("spec", "check"),
    [
        (LatencySpec("fixed", ms=25), lambda d: d == 25),
        (LatencySpec("uniform", min_ms=10, max_ms=20), lambda d: 10 <= d <= 20),
        (LatencySpec("lognormal", median_ms=50, sigma=0.8), lambda d: d > 0),
    ],
)
def test_latency_modes(spec: LatencySpec, check: object) -> None:
    engine = ChaosEngine(ChaosProfile(latency=spec))
    for i in range(30):
        assert check(engine.apply(req(i), ok(i)).delay_ms)  # type: ignore[operator]


def test_latency_probability_zero() -> None:
    engine = run(ChaosProfile(latency=LatencySpec("fixed", ms=5, probability=0)), n=20)
    assert engine.report.events == []


def test_timeout_adds_delay_and_error() -> None:
    engine = ChaosEngine(ChaosProfile(timeouts=TimeoutSpec(rate=1.0, after_ms=300)))
    decision = engine.apply(req(1), ok(1))
    assert decision.delay_ms == 300 and decision.response["error"]["code"] == -32001  # type: ignore[index]
    assert decision.faults == ["timeout"]


@pytest.mark.parametrize("kind", ["truncate", "drop_field", "wrong_type"])
def test_corruption_kinds(kind: str) -> None:
    engine = ChaosEngine(ChaosProfile(corruption=CorruptionSpec(rate=1.0, kinds=[kind])))
    decision = engine.apply(req(1), ok(1))
    if kind == "truncate":
        with pytest.raises(json.JSONDecodeError):
            json.loads(decision.payload())
    elif kind == "drop_field":
        assert decision.response == {"jsonrpc": "2.0", "id": 1}
    else:
        assert decision.response["result"]["content"] == "corrupted"  # type: ignore[index]
    assert decision.faults == [f"corrupt:{kind}"]


def test_rate_limit_burst_windows() -> None:
    spec = RateLimitSpec(after_calls=3, burst=2)
    assert [spec.limited(n) for n in range(1, 11)] == [False, False, False, True, True] * 2
    once = RateLimitSpec(after_calls=3, burst=2, repeat=False)
    assert [once.limited(n) for n in range(1, 11)] == [False, False, False, True, True] + [
        False
    ] * 5


def test_excluded_methods_are_untouched_and_uncounted() -> None:
    engine = ChaosEngine(ChaosProfile(errors=[ErrorRule(rate=1.0)]))
    response = ok(1)
    assert engine.apply(req(1, method="initialize"), response).response is response
    assert engine.report.calls == 0


def test_flags_overlay_and_parsers() -> None:
    profile = ChaosProfile().apply_flags(
        seed=9,
        latency="uniform:5:10",
        errors=["-32603:0.1", "-32029:0.5:search"],
        timeout_rate=0.2,
        timeout_ms=50,
        corrupt_rate=0.1,
        rate_limit_after=4,
        rate_limit_burst=2,
    )
    assert profile.seed == 9 and profile.latency.mode == "uniform"
    assert profile.errors[1].tools == ["search"] and profile.timeouts.after_ms == 50
    assert profile.rate_limit.enabled and parse_latency("lognormal:40").sigma == 0.5
    assert ChaosProfile().apply_flags(corrupt_kinds=["truncate"]).corruption.kinds == ["truncate"]
    with pytest.raises(ChaosConfigError):
        ChaosProfile().apply_flags(corrupt_kinds=["melt"])
    assert parse_error_flag("-32000:1").code == -32000


@pytest.mark.parametrize(
    "bad",
    [
        {"latency": {"mode": "sometimes"}},
        {"errors": [{"rate": 2}]},
        {"corruption": {"rate": 0.1, "kinds": ["explode"]}},
        {"surprise": 1},
        {"timeouts": {"rat": 0.1}},
    ],
)
def test_invalid_profiles(bad: dict[str, object]) -> None:
    with pytest.raises(ChaosConfigError):
        ChaosProfile.from_dict(bad)


@pytest.mark.parametrize("spec", ["fixed", "uniform:1", "weird:1", "fixed:x"])
def test_invalid_latency_flags(spec: str) -> None:
    with pytest.raises(ChaosConfigError):
        parse_latency(spec)


def test_report_save_roundtrip(tmp_path: Path) -> None:
    engine = run(ChaosProfile.load(EXAMPLE), n=50)
    data = json.loads(engine.report.save(tmp_path / "r.json").read_text())
    assert data["calls"] == 50 and len(data["events"]) == sum(data["counts"].values())
    assert engine.report.save(tmp_path / "r.yaml").read_text().startswith("profile:")
