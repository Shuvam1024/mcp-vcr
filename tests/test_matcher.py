import pytest

from mcp_vcr.matcher import Matcher, Strategy, flatten


def call(name: str, **args: object) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }


def test_canonical_ignores_key_order_and_id() -> None:
    a = {"jsonrpc": "2.0", "id": 1, "method": "m", "params": {"a": 1, "b": {"x": 1, "y": 2}}}
    b = {"method": "m", "id": 99, "jsonrpc": "2.0", "params": {"b": {"y": 2, "x": 1}, "a": 1}}
    assert Matcher(Strategy.CANONICAL).matches(a, b)


def test_exact_is_key_order_sensitive() -> None:
    a = {"method": "m", "params": {"a": 1, "b": 2}}
    b = {"method": "m", "params": {"b": 2, "a": 1}}
    exact = Matcher(Strategy.EXACT)
    assert not exact.matches(a, b) and exact.matches(a, dict(a))
    assert "key order" in exact.explain(a, b)[0]


def test_values_still_matter_for_canonical() -> None:
    assert not Matcher().matches(call("t", q="a"), call("t", q="b"))


def test_method_and_tool() -> None:
    m = Matcher(Strategy.METHOD_AND_TOOL)
    assert m.matches(call("search", q="a"), call("search", q="zzz"))
    assert not m.matches(call("search"), call("get"))
    read_a = {"method": "resources/read", "params": {"uri": "a://1"}}
    read_b = {"method": "resources/read", "params": {"uri": "a://2"}}
    assert not m.matches(read_a, read_b)
    assert m.matches({"method": "tools/list"}, {"method": "tools/list", "params": {}})


def test_fuzzy_ignore_paths_and_bare_keys() -> None:
    m = Matcher.create("fuzzy", ["params.arguments.request_id", "nonce"])
    a = call("t", q="x", request_id="r1", meta={"nonce": 1})
    b = call("t", q="x", request_id="r2", meta={"nonce": 2})
    assert m.matches(a, b)
    assert not Matcher().matches(a, b)


def test_fuzzy_wildcards_and_list_indices() -> None:
    m = Matcher.create("fuzzy", ["params.arguments.items.*.ts", "params.arguments.tags.0"])
    a = call("t", items=[{"v": 1, "ts": 1}, {"v": 2, "ts": 2}], tags=["a", "keep"])
    b = call("t", items=[{"v": 1, "ts": 9}, {"v": 2, "ts": 8}], tags=["b", "keep"])
    assert m.matches(a, b)


def test_fuzzy_normalises_uuids_and_timestamps() -> None:
    m = Matcher(Strategy.FUZZY)
    a = call("t", id="123e4567-e89b-12d3-a456-426614174000", at="2026-12-28T10:00:00Z")
    b = call("t", id="00000000-0000-4000-8000-000000000000", at="2027-01-01T00:00:00.123+00:00")
    assert m.matches(a, b)


def test_explain_lists_differences() -> None:
    diffs = Matcher().explain(call("t", q="a", n=1), call("t", q="b", extra=True))
    assert any("params.arguments.q: expected 'a', got 'b'" in d for d in diffs)
    assert any("params.arguments.n: missing" in d for d in diffs)
    assert any("params.arguments.extra: unexpected" in d for d in diffs)


def test_explain_truncates() -> None:
    a = call("t", **{f"k{i}": i for i in range(20)})
    diffs = Matcher().explain(a, call("t"), limit=3)
    assert len(diffs) == 4 and diffs[-1].startswith("... and")


def test_flatten() -> None:
    assert flatten({"a": {"b": [1, {"c": 2}]}, "e": {}}) == {"a.b.0": 1, "a.b.1.c": 2, "e": {}}


def test_unknown_strategy_rejected() -> None:
    with pytest.raises(ValueError):
        Matcher.create("nope")
