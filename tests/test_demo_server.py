import io
import json

import pytest

from mcp_vcr.demo_server import Tracker, serve, tool_definitions
from mcp_vcr.transport import Framing, MessageReader, MessageWriter


def call(
    t: Tracker, method: str, params: dict[str, object] | None = None, rid: int = 1
) -> dict[str, object]:
    msg: dict[str, object] = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    out = t.handle(msg)
    assert out is not None
    return out


def tool(t: Tracker, name: str, **args: object) -> dict[str, object]:
    result = call(t, "tools/call", {"name": name, "arguments": args})["result"]
    assert isinstance(result, dict)
    return result


def test_initialize_and_listings() -> None:
    t = Tracker()
    init = call(t, "initialize", {})["result"]
    assert init["serverInfo"]["name"] == "demo-tracker"  # type: ignore[index]
    names = [x["name"] for x in call(t, "tools/list")["result"]["tools"]]  # type: ignore[index]
    assert "add_comment" in names and len(names) == 6
    assert len(call(t, "resources/list")["result"]["resources"]) == 3  # type: ignore[index]
    assert len(call(t, "prompts/list")["result"]["prompts"]) == 2  # type: ignore[index]


def test_tool_flow_is_stateful() -> None:
    t = Tracker()
    created = tool(t, "create_issue", title="New", priority="high")
    assert created["structuredContent"]["issue"]["id"] == 5  # type: ignore[index]
    tool(t, "update_status", id=5, status="closed")
    closed = tool(t, "list_issues", status="closed")["structuredContent"]
    assert [i["id"] for i in closed["issues"]] == [5]  # type: ignore[index]


def test_tool_errors_are_in_band() -> None:
    t = Tracker()
    result = tool(t, "get_issue", id=99)
    assert result["isError"] is True
    assert "not found" in result["content"][0]["text"]  # type: ignore[index]


def test_protocol_errors() -> None:
    t = Tracker()
    assert call(t, "nope")["error"]["code"] == -32601  # type: ignore[index]
    assert call(t, "tools/call", {"name": "missing"})["error"]["code"] == -32602  # type: ignore[index]
    assert t.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_v2_contract_changes() -> None:
    v1 = {x["name"]: x for x in tool_definitions("v1")}
    v2 = {x["name"]: x for x in tool_definitions("v2")}
    assert "add_comment" not in v2 and "assign_issue" in v2
    assert "project" in v2["search_issues"]["inputSchema"]["required"]
    assert v2["get_issue"]["inputSchema"]["properties"]["id"]["type"] == "string"
    assert v1["get_issue"]["inputSchema"]["properties"]["id"]["type"] == "integer"
    listing = tool(Tracker("v2"), "list_issues")["structuredContent"]
    assert set(listing) == {"items", "total", "page"}  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Tracker("v3")


def test_resources_and_prompts() -> None:
    t = Tracker()
    stats = call(t, "resources/read", {"uri": "tracker://stats"})["result"]
    assert json.loads(stats["contents"][0]["text"])["total"] == 4  # type: ignore[index]
    prompt = call(t, "prompts/get", {"name": "triage_issue", "arguments": {"id": "1"}})["result"]
    assert "Triage issue #1" in prompt["messages"][0]["content"]["text"]  # type: ignore[index]


@pytest.mark.parametrize("framing", [Framing.NDJSON, Framing.CONTENT_LENGTH])
def test_serve_speaks_both_framings(framing: Framing) -> None:
    inp = io.BytesIO()
    w = MessageWriter(inp, framing)
    w.write({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    w.write({"jsonrpc": "2.0", "method": "notifications/initialized"})
    inp.write(b"{garbage\n")
    w.write({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    inp.seek(0)
    out = io.BytesIO()
    serve(Tracker(), inp, out)
    out.seek(0)
    reader = MessageReader(out)
    replies = list(reader)
    assert [r.get("id") for r in replies] == [1, None, 2]
    assert replies[1]["error"]["code"] == -32700
