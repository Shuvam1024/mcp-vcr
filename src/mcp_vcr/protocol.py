"""JSON-RPC 2.0 and MCP message models.

Messages travel through mcp-vcr as plain JSON objects (dicts) so that proxying never
reorders or drops fields. The dataclasses here are used wherever logic needs a typed
view: validation, classification, and building new messages such as error responses.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Final, TypeAlias

JSONRPC_VERSION: Final = "2.0"

JsonObject: TypeAlias = dict[str, Any]
RequestId: TypeAlias = str | int

# JSON-RPC 2.0 standard error codes.
PARSE_ERROR: Final = -32700
INVALID_REQUEST: Final = -32600
METHOD_NOT_FOUND: Final = -32601
INVALID_PARAMS: Final = -32602
INTERNAL_ERROR: Final = -32603

# Server-defined codes used by MCP and by mcp-vcr (reserved range -32000..-32099).
REQUEST_TIMEOUT: Final = -32001
RATE_LIMITED: Final = -32029
NO_MATCH: Final = -32099


class Method:
    """MCP method names that mcp-vcr understands."""

    INITIALIZE: Final = "initialize"
    INITIALIZED: Final = "notifications/initialized"
    PING: Final = "ping"
    TOOLS_LIST: Final = "tools/list"
    TOOLS_CALL: Final = "tools/call"
    RESOURCES_LIST: Final = "resources/list"
    RESOURCES_READ: Final = "resources/read"
    PROMPTS_LIST: Final = "prompts/list"
    PROMPTS_GET: Final = "prompts/get"
    CANCELLED: Final = "notifications/cancelled"


class ProtocolError(ValueError):
    """Raised when a JSON value is not a valid JSON-RPC 2.0 message."""

    def __init__(self, message: str, code: int = INVALID_REQUEST) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ErrorObject:
    code: int
    message: str
    data: Any = None

    def to_dict(self) -> JsonObject:
        out: JsonObject = {"code": self.code, "message": self.message}
        if self.data is not None:
            out["data"] = self.data
        return out


@dataclass(frozen=True, slots=True)
class Request:
    id: RequestId
    method: str
    params: JsonObject | list[Any] | None = None

    def to_dict(self) -> JsonObject:
        out: JsonObject = {"jsonrpc": JSONRPC_VERSION, "id": self.id, "method": self.method}
        if self.params is not None:
            out["params"] = self.params
        return out


@dataclass(frozen=True, slots=True)
class Notification:
    method: str
    params: JsonObject | list[Any] | None = None

    def to_dict(self) -> JsonObject:
        out: JsonObject = {"jsonrpc": JSONRPC_VERSION, "method": self.method}
        if self.params is not None:
            out["params"] = self.params
        return out


@dataclass(frozen=True, slots=True)
class Response:
    id: RequestId | None
    result: Any = None
    error: ErrorObject | None = None

    @property
    def is_error(self) -> bool:
        return self.error is not None

    def to_dict(self) -> JsonObject:
        out: JsonObject = {"jsonrpc": JSONRPC_VERSION, "id": self.id}
        if self.error is not None:
            out["error"] = self.error.to_dict()
        else:
            out["result"] = self.result
        return out


Message: TypeAlias = Request | Notification | Response


@dataclass(slots=True)
class ToolCall:
    """Typed view of the params of a `tools/call` request."""

    name: str
    arguments: JsonObject = field(default_factory=dict)


def _check_id(value: Any) -> RequestId:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ProtocolError(f"invalid id: {value!r}")
    return value


def parse_message(obj: Any) -> Message:
    """Validate a decoded JSON value and return its typed form."""
    if not isinstance(obj, dict):
        raise ProtocolError("message must be a JSON object")
    if obj.get("jsonrpc") != JSONRPC_VERSION:
        raise ProtocolError("missing or invalid 'jsonrpc' version")
    params = obj.get("params")
    if params is not None and not isinstance(params, (dict, list)):
        raise ProtocolError("'params' must be an object or array")
    if "method" in obj:
        method = obj["method"]
        if not isinstance(method, str) or not method:
            raise ProtocolError("'method' must be a non-empty string")
        if "id" in obj and obj["id"] is not None:
            return Request(id=_check_id(obj["id"]), method=method, params=params)
        return Notification(method=method, params=params)
    if "result" in obj or "error" in obj:
        if "result" in obj and "error" in obj:
            raise ProtocolError("response cannot have both 'result' and 'error'")
        raw_id = obj.get("id")
        rid = None if raw_id is None else _check_id(raw_id)
        if "error" in obj:
            err = obj["error"]
            if not isinstance(err, dict) or not isinstance(err.get("code"), int):
                raise ProtocolError("'error' must be an object with an integer 'code'")
            return Response(
                id=rid,
                error=ErrorObject(int(err["code"]), str(err.get("message", "")), err.get("data")),
            )
        return Response(id=rid, result=obj["result"])
    raise ProtocolError("message is neither a request, notification nor response")


def decode(text: str | bytes) -> Message:
    """Parse JSON text into a typed message."""
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid JSON: {exc.msg}", PARSE_ERROR) from exc
    return parse_message(obj)


def is_request(obj: Any) -> bool:
    return isinstance(obj, dict) and "method" in obj and obj.get("id") is not None


def is_notification(obj: Any) -> bool:
    return isinstance(obj, dict) and "method" in obj and obj.get("id") is None


def is_response(obj: Any) -> bool:
    return isinstance(obj, dict) and "method" not in obj and ("result" in obj or "error" in obj)


def tool_name(request: JsonObject) -> str | None:
    """Return the tool (tools/call) or prompt (prompts/get) name of a request."""
    params = request.get("params")
    if request.get("method") in (Method.TOOLS_CALL, Method.PROMPTS_GET) and isinstance(
        params, dict
    ):
        name = params.get("name")
        return name if isinstance(name, str) else None
    return None


def resource_uri(request: JsonObject) -> str | None:
    params = request.get("params")
    if request.get("method") == Method.RESOURCES_READ and isinstance(params, dict):
        uri = params.get("uri")
        return uri if isinstance(uri, str) else None
    return None


def endpoint_key(request: JsonObject) -> str:
    """Stable key used to group interactions: method plus tool, prompt or resource."""
    method = str(request.get("method", "?"))
    target = tool_name(request) or resource_uri(request)
    return f"{method}:{target}" if target else method


def response_is_error(response: JsonObject | None) -> bool:
    """True for JSON-RPC errors and for MCP tool results flagged with isError."""
    if response is None:
        return False
    if "error" in response:
        return True
    result = response.get("result")
    return isinstance(result, dict) and result.get("isError") is True


def make_error(
    request_id: RequestId | None, code: int, message: str, data: Any = None
) -> JsonObject:
    return Response(id=request_id, error=ErrorObject(code, message, data)).to_dict()


def make_result(request_id: RequestId, result: Any) -> JsonObject:
    return Response(id=request_id, result=result).to_dict()


def tool_call(request: JsonObject) -> ToolCall | None:
    """Typed view of a tools/call request, or None for any other message."""
    if request.get("method") != Method.TOOLS_CALL:
        return None
    params = request.get("params") or {}
    name = params.get("name") if isinstance(params, dict) else None
    if not isinstance(name, str):
        return None
    args = params.get("arguments") if isinstance(params, dict) else None
    return ToolCall(name=name, arguments=args if isinstance(args, dict) else {})
