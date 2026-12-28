import io
from pathlib import Path

import pytest

from mcp_vcr.cassette import Cassette
from mcp_vcr.matcher import Matcher, Strategy
from mcp_vcr.protocol import NO_MATCH
from mcp_vcr.replayer import ReplayEngine, ReplayServer
from mcp_vcr.transport import Framing, MessageReader, MessageWriter


def req(rid: int, method: str, params: object = None) -> dict[str, object]:
    out: dict[str, object] = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        out["params"] = params
    return out


def tool(rid: int, name: str, **args: object) -> dict[str, object]:
    return req(rid, "tools/call", {"name": name, "arguments": args})


@pytest.fixture
def cassette() -> Cassette:
    c = Cassette.new()
    c.record(req(1, "initialize", {}), {"jsonrpc": "2.0", "id": 1, "result": {"ok": "init"}})
    c.record(tool(2, "get", id=1), {"jsonrpc": "2.0", "id": 2, "result": {"n": 1}})
    c.record(tool(3, "get", id=2), {"jsonrpc": "2.0", "id": 3, "result": {"n": 2}})
    c.record(tool(4, "get", id=1), {"jsonrpc": "2.0", "id": 4, "result": {"n": 3}})
    c.record(req(5, "tools/list"), None)  # never answered: skipped by replay
    return c


def result(resp: dict[str, object] | None) -> object:
    assert resp is not None
    return resp.get("result", resp.get("error"))


def test_ordered_replay_rewrites_ids(cassette: Cassette) -> None:
    e = ReplayEngine(cassette)
    assert e.handle(req(100, "initialize", {})) == {
        "jsonrpc": "2.0",
        "id": 100,
        "result": {"ok": "init"},
    }
    assert result(e.handle(tool(101, "get", id=1))) == {"n": 1}
    assert e.remaining == 2 and len(e.interactions) == 4


def test_ordered_mismatch_has_diagnostics(cassette: Cassette) -> None:
    e = ReplayEngine(cassette)
    e.handle(req(1, "initialize", {}))
    resp = e.handle(tool(2, "get", id=2))
    assert resp is not None and resp["error"]["code"] == NO_MATCH  # type: ignore[index]
    data = resp["error"]["data"]  # type: ignore[index]
    assert data["expected"]["index"] == 1 and data["mode"] == "ordered"
    assert "params.arguments.id: expected 1, got 2" in data["differences"]
    assert e.stats.misses == 1


def test_stateful_sequence_serves_successive_responses(cassette: Cassette) -> None:
    e = ReplayEngine(cassette, mode="unordered")
    assert result(e.handle(tool(1, "get", id=1))) == {"n": 1}
    assert result(e.handle(tool(2, "get", id=1))) == {"n": 3}
    assert result(e.handle(tool(3, "get", id=2))) == {"n": 2}
    # all matches consumed: repeats fall back to the last served response
    assert result(e.handle(tool(4, "get", id=1))) == {"n": 3}
    assert e.stats.repeats == 1


def test_unordered_without_repeats_reports_closest(cassette: Cassette) -> None:
    e = ReplayEngine(cassette, mode="unordered", allow_repeats=False)
    e.handle(tool(1, "get", id=2))
    resp = e.handle(tool(2, "get", id=2))
    data = resp["error"]["data"]  # type: ignore[index]
    assert len(data["closest"]) == 3 and "hint" in data


def test_ordered_exhausted_then_repeat(cassette: Cassette) -> None:
    e = ReplayEngine(cassette)
    for r in (
        req(1, "initialize", {}),
        tool(2, "get", id=1),
        tool(3, "get", id=2),
        tool(4, "get", id=1),
    ):
        e.handle(r)
    assert result(e.handle(tool(5, "get", id=1))) == {"n": 3}
    strict = ReplayEngine(cassette, allow_repeats=False)
    for r in (
        req(1, "initialize", {}),
        tool(2, "get", id=1),
        tool(3, "get", id=2),
        tool(4, "get", id=1),
    ):
        strict.handle(r)
    assert "exhausted" in strict.handle(tool(5, "get", id=1))["error"]["data"]["hint"]  # type: ignore[index]


def test_method_and_tool_strategy(cassette: Cassette) -> None:
    e = ReplayEngine(cassette, Matcher(Strategy.METHOD_AND_TOOL), mode="unordered")
    assert result(e.handle(tool(1, "get", id=12345))) == {"n": 1}


def test_notifications_and_ping(cassette: Cassette) -> None:
    e = ReplayEngine(cassette)
    assert e.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert e.handle(req(9, "ping")) == {"jsonrpc": "2.0", "id": 9, "result": {}}
    assert e.stats.synthesized == 1
    assert e.handle({"jsonrpc": "2.0", "id": 3})["error"]["code"] == -32600  # type: ignore[index]


@pytest.mark.parametrize("framing", [Framing.NDJSON, Framing.CONTENT_LENGTH])
def test_replay_server_over_streams(cassette: Cassette, framing: Framing) -> None:
    inp = io.BytesIO()
    w = MessageWriter(inp, framing)
    w.write(req(1, "initialize", {}))
    w.write({"jsonrpc": "2.0", "method": "notifications/initialized"})
    inp.write(b"not json\n")
    w.write(tool(2, "nope"))
    inp.seek(0)
    out, log = io.BytesIO(), io.StringIO()
    stats = ReplayServer(ReplayEngine(cassette), log=log).serve(inp, out)
    out.seek(0)
    replies = list(MessageReader(out))
    assert replies[0]["result"] == {"ok": "init"}
    assert replies[1]["error"]["code"] == -32700 and replies[2]["error"]["code"] == NO_MATCH
    assert stats.served == 1 and stats.misses == 1 and "unmatched tools/call" in log.getvalue()


def test_replays_a_real_recording(recorded_v1: Path) -> None:
    cassette = Cassette.load(recorded_v1)
    engine = ReplayEngine(cassette)
    for interaction in cassette.interactions:
        response = engine.handle({**interaction.request, "id": "replayed"})
        assert response is not None and response["id"] == "replayed"
        assert response.get("result") == (interaction.response or {}).get("result")
    assert engine.remaining == 0 and engine.stats.misses == 0
