from pathlib import Path

import pytest

from mcp_vcr.cassette import Cassette, Interaction
from mcp_vcr.diff import (
    SchemaChange,
    compare_shapes,
    diff_cassettes,
    diff_tool_schemas,
    shape,
    shape_paths,
)


def tool(
    name: str, props: dict[str, object], required: list[str], desc: str = "d"
) -> dict[str, object]:
    schema = {"type": "object", "properties": props, "required": required}
    return {"name": name, "description": desc, "inputSchema": schema}


S = {"type": "string"}
INT = {"type": "integer"}


def kinds(changes: list[SchemaChange]) -> set[tuple[str, str | None, bool]]:
    return {(c.kind, c.param, c.breaking) for c in changes}


def test_tool_added_and_removed() -> None:
    changes = diff_tool_schemas(
        [tool("a", {}, []), tool("b", {}, [])], [tool("b", {}, []), tool("c", {}, [])]
    )
    assert {(c.kind, c.tool, c.breaking) for c in changes} == {
        ("tool_removed", "a", True),
        ("tool_added", "c", False),
    }


def test_parameter_rules() -> None:
    mode_before = {"type": "string", "enum": ["a", "b"]}
    mode_after = {"type": "string", "enum": ["a"]}
    before = [tool("t", {"q": S, "n": INT, "old": S, "opt": S, "mode": mode_before}, ["q", "opt"])]
    after = [
        tool(
            "t",
            {"q": S, "n": S, "opt": S, "proj": S, "extra": S, "mode": mode_after},
            ["q", "n", "proj"],
        )
    ]
    assert kinds(diff_tool_schemas(before, after)) == {
        ("param_removed", "old", True),
        ("param_made_required", "n", True),
        ("required_param_added", "proj", True),
        ("optional_param_added", "extra", False),
        ("param_made_optional", "opt", False),
        ("param_type_changed", "n", True),
        ("enum_values_removed", "mode", True),
    }


def test_description_change_is_not_breaking() -> None:
    changes = diff_tool_schemas([tool("t", {}, [], "x")], [tool("t", {}, [], "y")])
    assert kinds(changes) == {("description_changed", None, False)}


def test_identical_schemas_have_no_changes() -> None:
    tools = [tool("t", {"q": S}, ["q"])]
    assert diff_tool_schemas(tools, tools) == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"b": 1, "a": "x"}, "{a: str, b: num}"),
        ([1, 2, "x"], "[num|str]"),
        ([], "[]"),
        ({"ok": True, "n": None}, "{n: null, ok: bool}"),
    ],
)
def test_shape(value: object, expected: str) -> None:
    assert shape(value) == expected


def test_shape_paths_and_type_changes() -> None:
    assert shape_paths({"a": [{"b": 1}, {"b": "x"}], "c": [], "d": {}}) == {
        "$.a[].b": {"num", "str"},
        "$.c": {"[]"},
        "$.d": {"{}"},
    }

    def item(v: object) -> Interaction:
        return Interaction.from_exchange(0, {"method": "m"}, {"result": {"v": v}})

    drift = compare_shapes("m", [item(1)], [item("1")])
    assert drift is not None and drift.changed == ["$.v: num -> str"]
    assert drift.lines() == ["~ $.v: num -> str"]
    assert compare_shapes("m", [item(1)], [item(2)]) is None


def _cassette(
    name: str,
    latency: float,
    result: object,
    error: bool = False,
    tools: list[dict[str, object]] | None = None,
) -> Cassette:
    c = Cassette.new(name)
    if tools is not None:
        c.record(
            {"jsonrpc": "2.0", "id": 0, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 0, "result": {"tools": tools}},
            latency,
        )
    for i in range(1, 11):
        req = {
            "jsonrpc": "2.0",
            "id": i,
            "method": "tools/call",
            "params": {"name": "t", "arguments": {}},
        }
        resp = (
            {"jsonrpc": "2.0", "id": i, "error": {"code": -32603, "message": "boom"}}
            if error
            else {"jsonrpc": "2.0", "id": i, "result": result}
        )
        c.record(req, resp, latency * i)
    return c


def test_synthetic_diff_metrics() -> None:
    base = _cassette("base", 1.0, {"items": [1]}, tools=[tool("t", {}, [])])
    cand = _cassette("cand", 2.0, {"items": [1], "total": 1}, tools=[tool("t", {}, [])])
    d = diff_cassettes(base, cand)
    assert d.p95_ms.change_pct == pytest.approx(100.0, abs=1)
    (drift,) = d.shape_drift
    assert (
        drift.endpoint == "tools/call:t" and drift.added == ["$.total: num"] and not drift.removed
    )
    assert d.mean_response_bytes.change_pct > 0 and not d.new_errors
    (ep,) = [e for e in d.endpoints if e.endpoint == "tools/call:t"]
    assert ep.p95_change_pct == pytest.approx(100.0, abs=1) and ep.baseline is not None


def test_new_and_resolved_errors() -> None:
    ok = _cassette("ok", 1.0, {"x": 1})
    bad = _cassette("bad", 1.0, None, error=True)
    d = diff_cassettes(ok, bad)
    assert d.new_errors[0].endpoint == "tools/call:t" and d.new_errors[0].count == 10
    assert "-32603" in d.new_errors[0].message
    assert diff_cassettes(bad, ok).resolved_errors == ["tools/call:t"]
    assert "schema diff skipped" in d.notes[0]


def test_real_v1_vs_v2(recorded_v1: Path, recorded_v2: Path) -> None:
    d = diff_cassettes(Cassette.load(recorded_v1), Cassette.load(recorded_v2))
    breaking = {(c.kind, c.tool) for c in d.breaking_changes}
    assert ("tool_removed", "add_comment") in breaking
    assert ("required_param_added", "search_issues") in breaking
    assert ("param_type_changed", "get_issue") in breaking
    assert {e.endpoint for e in d.new_errors} >= {
        "tools/call:add_comment",
        "tools/call:search_issues",
    }
    drift = {s.endpoint: s for s in d.shape_drift}
    assert "tools/list" not in drift
    listing = drift["tools/call:list_issues"]
    assert "$.structuredContent.issues[].id: num" in listing.removed
    assert "$.structuredContent.total: num" in listing.added
    assert d.mean_response_bytes.change_pct > 0
    assert d.to_dict()["schema_changes"]


def test_self_diff_is_clean(recorded_v1: Path) -> None:
    c = Cassette.load(recorded_v1)
    d = diff_cassettes(c, c)
    assert not d.has_changes and d.p95_ms.change_pct == 0
