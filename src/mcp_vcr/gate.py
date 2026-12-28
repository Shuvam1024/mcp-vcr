"""CI regression gate over a DiffResult."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

from .diff import DiffResult
from .protocol import JsonObject


class GateConfigError(ValueError):
    pass


@dataclass
class GateConfig:
    fail_on_breaking_schema: bool = True
    fail_on_new_errors: bool = True
    fail_on_shape_drift: bool = False
    max_p95_regression_pct: float | None = 25.0
    max_p50_regression_pct: float | None = None
    max_payload_growth_pct: float | None = 50.0
    min_latency_ms_for_regression: float = 1.0

    @classmethod
    def from_dict(cls, data: JsonObject) -> GateConfig:
        names = {f.name for f in fields(cls)}
        unknown = set(data) - names
        if unknown:
            raise GateConfigError(f"unknown gate settings: {sorted(unknown)}")
        return cls(**data)

    @classmethod
    def load(cls, path: str | Path) -> GateConfig:
        text = Path(path).read_text(encoding="utf-8")
        data = json.loads(text) if str(path).endswith(".json") else yaml.safe_load(text)
        if isinstance(data, dict) and isinstance(data.get("gate"), dict):
            data = data["gate"]
        return cls.from_dict(data or {})

    def override(self, **values: Any) -> GateConfig:
        for key, value in values.items():
            if value is not None:
                setattr(self, key, value)
        return self


@dataclass
class GateCheck:
    name: str
    passed: bool
    detail: str
    skipped: bool = False


@dataclass
class GateResult:
    checks: list[GateCheck] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def exit_code(self) -> int:
        return 0 if self.passed else 1

    @property
    def failures(self) -> list[GateCheck]:
        return [c for c in self.checks if not c.passed]

    def to_dict(self) -> JsonObject:
        return {"passed": self.passed, "checks": [asdict(c) for c in self.checks]}


def _latency_check(
    name: str, base: float, cand: float, limit: float | None, floor_ms: float
) -> GateCheck:
    if limit is None:
        return GateCheck(name, True, "disabled", skipped=True)
    if max(base, cand) < floor_ms:
        return GateCheck(
            name, True, f"{base:.2f} -> {cand:.2f} ms (below {floor_ms} ms noise floor)"
        )
    change = (cand - base) / base * 100 if base > 0 else float("inf")
    detail = f"{base:.2f} -> {cand:.2f} ms ({change:+.1f}%, limit +{limit:g}%)"
    return GateCheck(name, change <= limit, detail)


def evaluate(diff: DiffResult, config: GateConfig | None = None) -> GateResult:
    cfg = config or GateConfig()
    result = GateResult()
    breaking = diff.breaking_changes
    result.checks.append(
        GateCheck(
            "breaking_schema_changes",
            not (cfg.fail_on_breaking_schema and breaking),
            "; ".join(f"{c.tool}: {c.detail}" for c in breaking) or "none",
            skipped=not cfg.fail_on_breaking_schema,
        )
    )
    result.checks.append(
        GateCheck(
            "new_errors",
            not (cfg.fail_on_new_errors and diff.new_errors),
            "; ".join(f"{e.endpoint} ({e.message})" for e in diff.new_errors) or "none",
            skipped=not cfg.fail_on_new_errors,
        )
    )
    result.checks.append(
        GateCheck(
            "response_shape_drift",
            not (cfg.fail_on_shape_drift and diff.shape_drift),
            ", ".join(s.endpoint for s in diff.shape_drift) or "none",
            skipped=not cfg.fail_on_shape_drift,
        )
    )
    floor = cfg.min_latency_ms_for_regression
    result.checks.append(
        _latency_check(
            "p95_latency",
            diff.p95_ms.baseline,
            diff.p95_ms.candidate,
            cfg.max_p95_regression_pct,
            floor,
        )
    )
    result.checks.append(
        _latency_check(
            "p50_latency",
            diff.p50_ms.baseline,
            diff.p50_ms.candidate,
            cfg.max_p50_regression_pct,
            floor,
        )
    )
    if cfg.max_payload_growth_pct is None:
        result.checks.append(GateCheck("payload_size", True, "disabled", skipped=True))
    else:
        agg = diff.mean_response_bytes
        result.checks.append(
            GateCheck(
                "payload_size",
                agg.change_pct <= cfg.max_payload_growth_pct,
                f"mean {agg.baseline:.0f} -> {agg.candidate:.0f} B ({agg.change_pct:+.1f}%, "
                f"limit +{cfg.max_payload_growth_pct:g}%)",
            )
        )
    return result
