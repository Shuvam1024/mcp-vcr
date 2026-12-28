"""Deterministic, seeded fault injection for MCP traffic.

A ChaosProfile declares which faults to inject; a ChaosEngine turns each
(request, response) pair into a ChaosDecision. Every rule draws from its own seeded
random stream exactly once per eligible call, so the same seed and the same request
sequence always produce the same faults, and adding a rule never shifts the draws of
the others. Every effect is logged to a ChaosReport for reproducibility.
"""

from __future__ import annotations

import copy
import json
import random
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .protocol import (
    INTERNAL_ERROR,
    RATE_LIMITED,
    REQUEST_TIMEOUT,
    JsonObject,
    Method,
    endpoint_key,
    make_error,
    tool_name,
)
from .transport import dumps

LATENCY_MODES = ("none", "fixed", "uniform", "lognormal")
CORRUPTION_KINDS = ("truncate", "drop_field", "wrong_type")


class ChaosConfigError(ValueError):
    """Raised for invalid chaos profiles or flags."""


def _rate(value: Any, name: str) -> float:
    rate = float(value)
    if not 0.0 <= rate <= 1.0:
        raise ChaosConfigError(f"{name} must be within [0, 1], got {rate}")
    return rate


@dataclass
class LatencySpec:
    mode: str = "none"
    ms: float = 0.0
    min_ms: float = 0.0
    max_ms: float = 0.0
    median_ms: float = 0.0
    sigma: float = 0.5
    probability: float = 1.0

    def __post_init__(self) -> None:
        if self.mode not in LATENCY_MODES:
            raise ChaosConfigError(f"latency mode must be one of {LATENCY_MODES}")
        self.probability = _rate(self.probability, "latency.probability")
        if self.mode == "uniform" and self.max_ms < self.min_ms:
            raise ChaosConfigError("latency.max_ms must be >= latency.min_ms")

    def sample(self, rng: random.Random) -> float:
        gate = rng.random()
        value = {
            "none": 0.0,
            "fixed": self.ms,
            "uniform": rng.uniform(self.min_ms, self.max_ms),
            "lognormal": self.median_ms * rng.lognormvariate(0.0, self.sigma),
        }[self.mode]
        return round(value, 3) if gate < self.probability else 0.0


@dataclass
class ErrorRule:
    code: int = INTERNAL_ERROR
    rate: float = 0.0
    message: str = ""
    methods: list[str] | None = None
    tools: list[str] | None = None

    def __post_init__(self) -> None:
        self.rate = _rate(self.rate, "errors[].rate")
        if not self.message:
            self.message = {
                RATE_LIMITED: "Rate limit exceeded",
                REQUEST_TIMEOUT: "Request timed out",
            }.get(self.code, "Internal error")

    def applies(self, request: JsonObject) -> bool:
        if self.methods and request.get("method") not in self.methods:
            return False
        return not (self.tools and tool_name(request) not in self.tools)


@dataclass
class TimeoutSpec:
    rate: float = 0.0
    after_ms: float = 1000.0

    def __post_init__(self) -> None:
        self.rate = _rate(self.rate, "timeouts.rate")


@dataclass
class CorruptionSpec:
    rate: float = 0.0
    kinds: list[str] = field(default_factory=lambda: list(CORRUPTION_KINDS))

    def __post_init__(self) -> None:
        self.rate = _rate(self.rate, "corruption.rate")
        bad = set(self.kinds) - set(CORRUPTION_KINDS)
        if bad or not self.kinds:
            raise ChaosConfigError(
                f"corruption.kinds must be a non-empty subset of {CORRUPTION_KINDS}"
            )


@dataclass
class RateLimitSpec:
    after_calls: int = 0
    burst: int = 1
    code: int = RATE_LIMITED
    message: str = "Rate limit exceeded"
    repeat: bool = True

    @property
    def enabled(self) -> bool:
        return self.after_calls > 0 and self.burst > 0

    def limited(self, call_number: int) -> bool:
        """call_number is 1-based. Calls (after_calls, after_calls + burst] fail."""
        if not self.enabled:
            return False
        period = self.after_calls + self.burst
        if not self.repeat and call_number > period:
            return False
        return (call_number - 1) % period >= self.after_calls


@dataclass
class ChaosProfile:
    seed: int = 0
    latency: LatencySpec = field(default_factory=LatencySpec)
    errors: list[ErrorRule] = field(default_factory=list)
    timeouts: TimeoutSpec = field(default_factory=TimeoutSpec)
    corruption: CorruptionSpec = field(default_factory=CorruptionSpec)
    rate_limit: RateLimitSpec = field(default_factory=RateLimitSpec)
    exclude_methods: list[str] = field(default_factory=lambda: [Method.INITIALIZE])

    @classmethod
    def from_dict(cls, data: JsonObject) -> ChaosProfile:
        known = {
            "seed",
            "latency",
            "errors",
            "timeouts",
            "corruption",
            "rate_limit",
            "exclude_methods",
        }
        unknown = set(data) - known
        if unknown:
            raise ChaosConfigError(f"unknown chaos profile keys: {sorted(unknown)}")
        try:
            return cls(
                seed=int(data.get("seed", 0)),
                latency=LatencySpec(**(data.get("latency") or {})),
                errors=[ErrorRule(**e) for e in data.get("errors") or []],
                timeouts=TimeoutSpec(**(data.get("timeouts") or {})),
                corruption=CorruptionSpec(**(data.get("corruption") or {})),
                rate_limit=RateLimitSpec(**(data.get("rate_limit") or {})),
                exclude_methods=list(data.get("exclude_methods", [Method.INITIALIZE])),
            )
        except TypeError as exc:
            raise ChaosConfigError(f"invalid chaos profile: {exc}") from exc

    @classmethod
    def load(cls, path: str | Path) -> ChaosProfile:
        text = Path(path).read_text(encoding="utf-8")
        data = json.loads(text) if str(path).endswith(".json") else yaml.safe_load(text)
        return cls.from_dict(data or {})

    def to_dict(self) -> JsonObject:
        return asdict(self)

    def apply_flags(
        self,
        *,
        seed: int | None = None,
        latency: str | None = None,
        errors: list[str] | None = None,
        timeout_rate: float | None = None,
        timeout_ms: float | None = None,
        corrupt_rate: float | None = None,
        corrupt_kinds: list[str] | None = None,
        rate_limit_after: int | None = None,
        rate_limit_burst: int | None = None,
    ) -> ChaosProfile:
        """Overlay CLI flags. Returns self for chaining."""
        if seed is not None:
            self.seed = seed
        if latency:
            self.latency = parse_latency(latency)
        for spec in errors or []:
            self.errors.append(parse_error_flag(spec))
        if timeout_rate is not None:
            self.timeouts.rate = _rate(timeout_rate, "--timeout-rate")
        if timeout_ms is not None:
            self.timeouts.after_ms = timeout_ms
        if corrupt_rate is not None:
            self.corruption.rate = _rate(corrupt_rate, "--corrupt-rate")
        if corrupt_kinds:
            self.corruption = CorruptionSpec(self.corruption.rate, list(corrupt_kinds))
        if rate_limit_after is not None:
            self.rate_limit.after_calls = rate_limit_after
        if rate_limit_burst is not None:
            self.rate_limit.burst = rate_limit_burst
        return self


def parse_latency(spec: str) -> LatencySpec:
    """``fixed:MS``, ``uniform:MIN:MAX`` or ``lognormal:MEDIAN[:SIGMA]``."""
    parts = spec.split(":")
    try:
        nums = [float(p) for p in parts[1:]]
        if parts[0] == "fixed" and len(nums) == 1:
            return LatencySpec("fixed", ms=nums[0])
        if parts[0] == "uniform" and len(nums) == 2:
            return LatencySpec("uniform", min_ms=nums[0], max_ms=nums[1])
        if parts[0] == "lognormal" and len(nums) in (1, 2):
            return LatencySpec(
                "lognormal", median_ms=nums[0], sigma=nums[1] if len(nums) == 2 else 0.5
            )
    except ValueError:
        pass
    raise ChaosConfigError(
        f"invalid latency spec {spec!r}; use fixed:MS, uniform:MIN:MAX or lognormal:MEDIAN[:SIGMA]"
    )


def parse_error_flag(spec: str) -> ErrorRule:
    """``CODE:RATE[:TOOL]``, e.g. ``-32603:0.1`` or ``-32029:0.5:search_issues``."""
    parts = spec.split(":")
    try:
        code, rate = int(parts[0]), float(parts[1])
    except (IndexError, ValueError) as exc:
        raise ChaosConfigError(f"invalid error spec {spec!r}; use CODE:RATE[:TOOL]") from exc
    return ErrorRule(code=code, rate=rate, tools=[parts[2]] if len(parts) > 2 else None)


@dataclass
class ChaosEvent:
    call: int
    method: str
    endpoint: str
    fault: str
    detail: str
    delay_ms: float

    def to_dict(self) -> JsonObject:
        return asdict(self)


@dataclass
class ChaosDecision:
    response: JsonObject | None
    raw: str | None = None
    delay_ms: float = 0.0
    faults: list[str] = field(default_factory=list)

    def payload(self) -> str:
        """The exact text to put on the wire."""
        if self.raw is not None:
            return self.raw
        return dumps(self.response)


@dataclass
class ChaosReport:
    profile: JsonObject
    calls: int = 0
    events: list[ChaosEvent] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for event in self.events:
            out[event.fault] = out.get(event.fault, 0) + 1
        return out

    def to_dict(self) -> JsonObject:
        return {
            "profile": self.profile,
            "calls": self.calls,
            "counts": self.counts(),
            "events": [e.to_dict() for e in self.events],
        }

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = self.to_dict()
        if target.suffix in (".yaml", ".yml"):
            target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        else:
            target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return target


class ChaosEngine:
    """Applies a ChaosProfile to responses, deterministically."""

    STREAMS = ("latency", "timeout", "error", "corruption", "corruption_kind")

    def __init__(self, profile: ChaosProfile) -> None:
        self.profile = profile
        self._rng = {name: random.Random(f"{profile.seed}:{name}") for name in self.STREAMS}
        self.report = ChaosReport(profile=profile.to_dict())

    def apply(self, request: JsonObject, response: JsonObject) -> ChaosDecision:
        method = str(request.get("method", ""))
        if method in self.profile.exclude_methods:
            return ChaosDecision(response)
        self.report.calls += 1
        call = self.report.calls
        p = self.profile
        draws = {name: self._rng[name].random() for name in ("timeout", "error", "corruption")}
        delay = p.latency.sample(self._rng["latency"])
        kind = self._rng["corruption_kind"].choice(p.corruption.kinds)
        decision = ChaosDecision(response, delay_ms=delay)
        rid = request.get("id")

        if p.rate_limit.limited(call):
            decision.response = make_error(
                rid, p.rate_limit.code, p.rate_limit.message, {"retry_after_ms": 1000}
            )
            self._log(decision, call, request, "rate_limit", f"call {call} inside burst window")
        elif draws["timeout"] < p.timeouts.rate:
            decision.delay_ms += p.timeouts.after_ms
            decision.response = make_error(rid, REQUEST_TIMEOUT, "Request timed out")
            self._log(decision, call, request, "timeout", f"after {p.timeouts.after_ms} ms")
        elif rule := self._error_rule(request, draws["error"]):
            decision.response = make_error(rid, rule.code, rule.message)
            self._log(decision, call, request, "error", f"code {rule.code}")
        elif draws["corruption"] < p.corruption.rate:
            self._corrupt(decision, response, kind)
            self._log(decision, call, request, f"corrupt:{kind}", _CORRUPT_DETAIL[kind])
        if delay > 0:
            self._log(decision, call, request, "latency", f"+{delay} ms", record_fault=False)
        return decision

    def _error_rule(self, request: JsonObject, draw: float) -> ErrorRule | None:
        """One draw per call; rules partition [0, 1) cumulatively in declaration order."""
        threshold = 0.0
        for rule in self.profile.errors:
            if not rule.applies(request):
                continue
            threshold += rule.rate
            if draw < threshold:
                return rule
        return None

    @staticmethod
    def _corrupt(decision: ChaosDecision, response: JsonObject, kind: str) -> None:
        if kind == "truncate":
            text = dumps(response)
            decision.raw = text[: max(1, len(text) // 2)]
            decision.response = None
        elif kind == "drop_field":
            decision.response = {k: v for k, v in response.items() if k not in ("result", "error")}
        else:
            broken = copy.deepcopy(response)
            result = broken.get("result")
            if isinstance(result, dict) and "content" in result:
                result["content"] = "corrupted"
            else:
                broken["result"] = "corrupted"
            decision.response = broken

    def _log(
        self,
        decision: ChaosDecision,
        call: int,
        request: JsonObject,
        fault: str,
        detail: str,
        record_fault: bool = True,
    ) -> None:
        if record_fault:
            decision.faults.append(fault)
        self.report.events.append(
            ChaosEvent(
                call,
                str(request.get("method")),
                endpoint_key(request),
                fault,
                detail,
                decision.delay_ms,
            )
        )


_CORRUPT_DETAIL = {
    "truncate": "response JSON cut in half (invalid on the wire)",
    "drop_field": "'result'/'error' member removed",
    "wrong_type": "result content replaced with a string",
}
