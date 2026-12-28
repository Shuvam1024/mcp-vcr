"""Contract diffing between a baseline and a candidate cassette."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from .cassette import Cassette, Interaction
from .protocol import JsonObject
from .stats import mean, pct_change, percentile


@dataclass(frozen=True)
class SchemaChange:
    kind: str
    tool: str
    detail: str
    breaking: bool
    param: str | None = None


@dataclass(frozen=True)
class ShapeDrift:
    endpoint: str
    added: list[str]
    removed: list[str]
    changed: list[str]

    def lines(self) -> list[str]:
        return (
            [f"- {p}" for p in self.removed]
            + [f"+ {p}" for p in self.added]
            + [f"~ {p}" for p in self.changed]
        )


@dataclass(frozen=True)
class NewError:
    endpoint: str
    message: str
    count: int


@dataclass
class EndpointStats:
    endpoint: str
    calls: int
    errors: int
    p50_ms: float
    p95_ms: float
    mean_bytes: float

    @classmethod
    def of(cls, endpoint: str, items: list[Interaction]) -> EndpointStats:
        lat = [i.latency_ms for i in items if i.response is not None]
        return cls(
            endpoint=endpoint,
            calls=len(items),
            errors=sum(1 for i in items if i.error),
            p50_ms=round(percentile(lat, 50), 3),
            p95_ms=round(percentile(lat, 95), 3),
            mean_bytes=round(mean([i.response_bytes for i in items]), 1),
        )


@dataclass
class EndpointDelta:
    endpoint: str
    baseline: EndpointStats | None
    candidate: EndpointStats | None

    @property
    def p95_change_pct(self) -> float | None:
        if self.baseline is None or self.candidate is None:
            return None
        return round(pct_change(self.baseline.p95_ms, self.candidate.p95_ms), 1)

    @property
    def bytes_change_pct(self) -> float | None:
        if self.baseline is None or self.candidate is None:
            return None
        return round(pct_change(self.baseline.mean_bytes, self.candidate.mean_bytes), 1)


@dataclass
class Aggregate:
    baseline: float
    candidate: float

    @property
    def change_pct(self) -> float:
        return round(pct_change(self.baseline, self.candidate), 1)

    def to_dict(self) -> JsonObject:
        return {
            "baseline": self.baseline,
            "candidate": self.candidate,
            "change_pct": self.change_pct,
        }


@dataclass
class DiffResult:
    baseline_name: str
    candidate_name: str
    schema_changes: list[SchemaChange] = field(default_factory=list)
    shape_drift: list[ShapeDrift] = field(default_factory=list)
    new_errors: list[NewError] = field(default_factory=list)
    resolved_errors: list[str] = field(default_factory=list)
    endpoints: list[EndpointDelta] = field(default_factory=list)
    p50_ms: Aggregate = field(default_factory=lambda: Aggregate(0.0, 0.0))
    p95_ms: Aggregate = field(default_factory=lambda: Aggregate(0.0, 0.0))
    mean_response_bytes: Aggregate = field(default_factory=lambda: Aggregate(0.0, 0.0))
    notes: list[str] = field(default_factory=list)

    @property
    def breaking_changes(self) -> list[SchemaChange]:
        return [c for c in self.schema_changes if c.breaking]

    @property
    def has_changes(self) -> bool:
        return bool(self.schema_changes or self.shape_drift or self.new_errors)

    def to_dict(self) -> JsonObject:
        return {
            "baseline": self.baseline_name,
            "candidate": self.candidate_name,
            "schema_changes": [asdict(c) for c in self.schema_changes],
            "shape_drift": [asdict(s) for s in self.shape_drift],
            "new_errors": [asdict(e) for e in self.new_errors],
            "resolved_errors": self.resolved_errors,
            "latency": {"p50_ms": self.p50_ms.to_dict(), "p95_ms": self.p95_ms.to_dict()},
            "mean_response_bytes": self.mean_response_bytes.to_dict(),
            "endpoints": [
                {
                    "endpoint": e.endpoint,
                    "baseline": asdict(e.baseline) if e.baseline else None,
                    "candidate": asdict(e.candidate) if e.candidate else None,
                    "p95_change_pct": e.p95_change_pct,
                    "bytes_change_pct": e.bytes_change_pct,
                }
                for e in self.endpoints
            ],
            "notes": self.notes,
        }


# -- schema ---------------------------------------------------------------------------


def _type_of(schema: Any) -> str:
    if not isinstance(schema, dict):
        return "any"
    kind = schema.get("type")
    if isinstance(kind, list):
        return "|".join(sorted(str(k) for k in kind))
    if kind is None and "enum" in schema:
        return "enum"
    return str(kind) if kind is not None else "any"


def diff_tool_schemas(
    baseline: Iterable[JsonObject], candidate: Iterable[JsonObject]
) -> list[SchemaChange]:
    base = {str(t.get("name")): t for t in baseline}
    cand = {str(t.get("name")): t for t in candidate}
    changes: list[SchemaChange] = []
    for name in sorted(base.keys() - cand.keys()):
        changes.append(SchemaChange("tool_removed", name, f"tool '{name}' was removed", True))
    for name in sorted(cand.keys() - base.keys()):
        changes.append(SchemaChange("tool_added", name, f"tool '{name}' was added", False))
    for name in sorted(base.keys() & cand.keys()):
        changes.extend(_diff_tool(name, base[name], cand[name]))
    return changes


def _diff_tool(name: str, before: JsonObject, after: JsonObject) -> list[SchemaChange]:
    changes: list[SchemaChange] = []
    sb = before.get("inputSchema") or {}
    sa = after.get("inputSchema") or {}
    pb: JsonObject = sb.get("properties") or {}
    pa: JsonObject = sa.get("properties") or {}
    rb = set(sb.get("required") or [])
    ra = set(sa.get("required") or [])

    def add(kind: str, param: str | None, detail: str, breaking: bool) -> None:
        changes.append(SchemaChange(kind, name, detail, breaking, param))

    for p in sorted(pb.keys() - pa.keys()):
        add("param_removed", p, f"parameter '{p}' was removed", True)
    for p in sorted(ra - rb):
        if p in pb:
            add("param_made_required", p, f"parameter '{p}' is now required", True)
        else:
            add("required_param_added", p, f"new required parameter '{p}'", True)
    for p in sorted(pa.keys() - pb.keys() - ra):
        add("optional_param_added", p, f"new optional parameter '{p}'", False)
    for p in sorted(rb - ra):
        if p in pa:
            add("param_made_optional", p, f"parameter '{p}' is now optional", False)
    for p in sorted(pb.keys() & pa.keys()):
        tb, ta = _type_of(pb[p]), _type_of(pa[p])
        if tb != ta:
            add("param_type_changed", p, f"parameter '{p}' type {tb} -> {ta}", True)
        eb, ea = pb[p].get("enum"), pa[p].get("enum")
        if isinstance(eb, list) and isinstance(ea, list):
            removed = [v for v in eb if v not in ea]
            if removed:
                add("enum_values_removed", p, f"parameter '{p}' no longer accepts {removed}", True)
    if (before.get("description") or "") != (after.get("description") or ""):
        add("description_changed", None, "tool description changed", False)
    return changes


# -- response shape -------------------------------------------------------------------


def shape(value: Any, depth: int = 0) -> str:
    """Type signature of a JSON value: keys and types, not values."""
    if depth > 12:
        return "..."
    if isinstance(value, dict):
        inner = ", ".join(f"{k}: {shape(v, depth + 1)}" for k, v in sorted(value.items()))
        return "{" + inner + "}"
    if isinstance(value, list):
        return "[" + "|".join(sorted({shape(v, depth + 1) for v in value})) + "]"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "num"
    if isinstance(value, str):
        return "str"
    return "null"


def shape_paths(value: Any, prefix: str = "$") -> dict[str, set[str]]:
    """Map every leaf path of a JSON value to its type(s); list items share ``[]``."""
    out: dict[str, set[str]] = {}

    def visit(node: Any, path: str) -> None:
        if isinstance(node, dict) and node:
            for key, child in node.items():
                visit(child, f"{path}.{key}")
        elif isinstance(node, list) and node:
            for child in node:
                visit(child, f"{path}[]")
        else:
            kind = (
                "[]" if isinstance(node, list) else "{}" if isinstance(node, dict) else shape(node)
            )
            out.setdefault(path, set()).add(kind)

    visit(value, prefix)
    return out


def _endpoint_paths(items: list[Interaction]) -> dict[str, set[str]]:
    merged: dict[str, set[str]] = {}
    for item in items:
        if item.error or item.response is None:
            continue
        for path, kinds in shape_paths(item.response.get("result")).items():
            merged.setdefault(path, set()).update(kinds)
    return merged


def compare_shapes(
    endpoint: str, base: list[Interaction], cand: list[Interaction]
) -> ShapeDrift | None:
    bp, cp = _endpoint_paths(base), _endpoint_paths(cand)
    if not bp or not cp or bp == cp:
        return None

    def fmt(kinds: set[str]) -> str:
        return "|".join(sorted(kinds))

    added = [f"{p}: {fmt(cp[p])}" for p in sorted(cp.keys() - bp.keys())]
    removed = [f"{p}: {fmt(bp[p])}" for p in sorted(bp.keys() - cp.keys())]
    changed = [
        f"{p}: {fmt(bp[p])} -> {fmt(cp[p])}"
        for p in sorted(bp.keys() & cp.keys())
        if bp[p] != cp[p]
    ]
    return ShapeDrift(endpoint, added, removed, changed)


# Endpoints whose results are already covered by the schema diff.
_SHAPE_EXEMPT = {"tools/list"}


def _error_message(item: Interaction) -> str:
    response = item.response or {}
    if "error" in response:
        err = response["error"]
        return f"{err.get('code')}: {err.get('message')}"
    content = (response.get("result") or {}).get("content") or []
    texts = [c.get("text", "") for c in content if isinstance(c, dict)]
    return "isError: " + (" ".join(texts)[:160] or "tool reported an error")


# -- entry point -----------------------------------------------------------------------


def diff_cassettes(baseline: Cassette, candidate: Cassette) -> DiffResult:
    result = DiffResult(
        baseline_name=str(baseline.metadata.get("name", "baseline")),
        candidate_name=str(candidate.metadata.get("name", "candidate")),
    )
    if baseline.tools is not None and candidate.tools is not None:
        result.schema_changes = diff_tool_schemas(baseline.tools, candidate.tools)
    else:
        result.notes.append("schema diff skipped: a cassette has no tools/list snapshot")

    base_groups = baseline.by_endpoint()
    cand_groups = candidate.by_endpoint()
    for endpoint in sorted(base_groups.keys() | cand_groups.keys()):
        b = base_groups.get(endpoint, [])
        c = cand_groups.get(endpoint, [])
        result.endpoints.append(
            EndpointDelta(
                endpoint,
                EndpointStats.of(endpoint, b) if b else None,
                EndpointStats.of(endpoint, c) if c else None,
            )
        )
        if not b or not c:
            continue
        b_err = sum(1 for i in b if i.error)
        c_err = [i for i in c if i.error]
        if b_err == 0 and c_err:
            result.new_errors.append(NewError(endpoint, _error_message(c_err[0]), len(c_err)))
        elif b_err and not c_err:
            result.resolved_errors.append(endpoint)
        if endpoint not in _SHAPE_EXEMPT:
            drift = compare_shapes(endpoint, b, c)
            if drift is not None:
                result.shape_drift.append(drift)

    only_base = [e for e in base_groups if e not in cand_groups]
    if only_base:
        result.notes.append(f"endpoints not exercised by candidate: {', '.join(sorted(only_base))}")
    bl, cl = baseline.latencies(), candidate.latencies()
    result.p50_ms = Aggregate(round(percentile(bl, 50), 3), round(percentile(cl, 50), 3))
    result.p95_ms = Aggregate(round(percentile(bl, 95), 3), round(percentile(cl, 95), 3))
    result.mean_response_bytes = Aggregate(
        round(mean([i.response_bytes for i in baseline.interactions]), 1),
        round(mean([i.response_bytes for i in candidate.interactions]), 1),
    )
    return result
