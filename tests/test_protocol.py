import pytest

from mcp_vcr import protocol as p


def test_parse_request() -> None:
    msg = p.parse_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert isinstance(msg, p.Request)
    assert msg.id == 1 and msg.method == "tools/list" and msg.params is None


def test_parse_notification_has_no_id() -> None:
    msg = p.parse_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert isinstance(msg, p.Notification)


def test_parse_result_response() -> None:
    msg = p.parse_message({"jsonrpc": "2.0", "id": "a", "result": {"tools": []}})
    assert isinstance(msg, p.Response)
    assert not msg.is_error and msg.result == {"tools": []}


def test_parse_error_response() -> None:
    msg = p.parse_message(
        {"jsonrpc": "2.0", "id": 2, "error": {"code": -32601, "message": "nope", "data": 1}}
    )
    assert isinstance(msg, p.Response) and msg.error is not None
    assert msg.error.code == p.METHOD_NOT_FOUND and msg.error.data == 1


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {"id": 1, "method": "x"},
        {"jsonrpc": "1.0", "id": 1, "method": "x"},
        {"jsonrpc": "2.0", "id": 1, "method": ""},
        {"jsonrpc": "2.0", "id": True, "method": "x"},
        {"jsonrpc": "2.0", "id": 1, "method": "x", "params": 3},
        {"jsonrpc": "2.0", "id": 1, "result": 1, "error": {"code": 1}},
        {"jsonrpc": "2.0", "id": 1, "error": {"message": "no code"}},
        {"jsonrpc": "2.0", "id": 1},
    ],
)
def test_invalid_messages_raise(bad: object) -> None:
    with pytest.raises(p.ProtocolError):
        p.parse_message(bad)


def test_decode_invalid_json_is_parse_error() -> None:
    with pytest.raises(p.ProtocolError) as info:
        p.decode("{not json")
    assert info.value.code == p.PARSE_ERROR


def test_roundtrip_to_dict() -> None:
    req = p.Request(id=7, method="tools/call", params={"name": "x"})
    assert p.parse_message(req.to_dict()) == req
    note = p.Notification(method="notifications/initialized")
    assert p.parse_message(note.to_dict()) == note
    err = p.Response(id=7, error=p.ErrorObject(-32603, "boom"))
    assert p.parse_message(err.to_dict()) == err


def test_classifiers() -> None:
    req = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    resp = {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert p.is_request(req) and not p.is_request(note) and not p.is_request(resp)
    assert p.is_notification(note) and not p.is_notification(req)
    assert p.is_response(resp) and not p.is_response(req)


def test_tool_name_and_endpoint_key() -> None:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search"}}
    prompt = {"jsonrpc": "2.0", "id": 2, "method": "prompts/get", "params": {"name": "triage"}}
    read = {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "a://b"}}
    listing = {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}
    assert p.tool_name(call) == "search"
    assert p.endpoint_key(call) == "tools/call:search"
    assert p.endpoint_key(prompt) == "prompts/get:triage"
    assert p.endpoint_key(read) == "resources/read:a://b"
    assert p.endpoint_key(listing) == "tools/list"
    assert p.tool_name(listing) is None


def test_response_is_error_detects_mcp_is_error() -> None:
    assert p.response_is_error({"jsonrpc": "2.0", "id": 1, "error": {"code": 1, "message": ""}})
    assert p.response_is_error({"jsonrpc": "2.0", "id": 1, "result": {"isError": True}})
    assert not p.response_is_error({"jsonrpc": "2.0", "id": 1, "result": {"isError": False}})
    assert not p.response_is_error(None)


def test_tool_call_view() -> None:
    call = p.tool_call(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "t", "arguments": {"a": 1}},
        }
    )
    assert call == p.ToolCall(name="t", arguments={"a": 1})
    assert p.tool_call({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) is None


def test_make_error_shape() -> None:
    err = p.make_error(5, p.NO_MATCH, "no match", {"k": 1})
    assert err == {
        "jsonrpc": "2.0",
        "id": 5,
        "error": {"code": -32099, "message": "no match", "data": {"k": 1}},
    }
