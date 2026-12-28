"""A minimal stdio MCP client used by ``mcp-vcr exercise``, benchmarks and tests."""

from __future__ import annotations

import itertools
import queue
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .protocol import JsonObject, Method, ProtocolError, response_is_error
from .transport import Framing, MessageReader, MessageWriter


class MalformedResponse(Exception):
    """The server sent bytes that are not valid JSON."""

    def __init__(self, raw: bytes) -> None:
        super().__init__(f"malformed message from server: {raw[:80]!r}")
        self.raw = raw


_EOF = object()


class StdioClient:
    """Spawn an MCP server command and talk to it over stdio."""

    def __init__(
        self,
        command: Sequence[str],
        framing: Framing = Framing.NDJSON,
        timeout: float = 15.0,
        env: dict[str, str] | None = None,
        stderr: Any = None,
    ) -> None:
        self.timeout = timeout
        self.proc = subprocess.Popen(
            list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, env=env
        )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self._writer = MessageWriter(self.proc.stdin, framing)
        self._reader = MessageReader(self.proc.stdout)
        self._inbox: queue.Queue[Any] = queue.Queue()
        self._ids = itertools.count(1)
        self.notifications: list[JsonObject] = []
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        while True:
            try:
                raw = self._reader.read_raw()
            except (ProtocolError, ValueError, OSError):
                break
            if raw is None:
                break
            try:
                self._inbox.put(raw.json())
            except ProtocolError:
                self._inbox.put(MalformedResponse(raw.data))
        self._inbox.put(_EOF)

    def request(self, method: str, params: JsonObject | None = None) -> JsonObject:
        rid = next(self._ids)
        message: JsonObject = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            message["params"] = params
        self._writer.write(message)
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no response to {method} within {self.timeout}s")
            try:
                item = self._inbox.get(timeout=remaining)
            except queue.Empty:
                continue
            if item is _EOF:
                self._inbox.put(_EOF)
                raise ConnectionError("server closed the connection")
            if isinstance(item, MalformedResponse):
                raise item
            if isinstance(item, dict) and item.get("id") == rid and "method" not in item:
                return item
            if isinstance(item, dict):
                self.notifications.append(item)

    def notify(self, method: str, params: JsonObject | None = None) -> None:
        message: JsonObject = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._writer.write(message)

    def initialize(self, client_name: str = "mcp-vcr-client") -> JsonObject:
        response = self.request(
            Method.INITIALIZE,
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": "1.0"},
            },
        )
        self.notify(Method.INITIALIZED)
        return response

    def call_tool(self, name: str, arguments: JsonObject | None = None) -> JsonObject:
        return self.request(Method.TOOLS_CALL, {"name": name, "arguments": arguments or {}})

    def close(self, timeout: float = 10.0) -> int:
        self._writer.close()
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            return self.proc.wait()

    def __enter__(self) -> StdioClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# A scripted "agent session" against the demo tracker. It touches every MCP surface.
WORKLOAD: list[tuple[str, JsonObject | None]] = [
    (Method.TOOLS_LIST, None),
    (Method.RESOURCES_LIST, None),
    (Method.PROMPTS_LIST, None),
    (Method.TOOLS_CALL, {"name": "list_issues", "arguments": {"status": "open", "limit": 10}}),
    (Method.TOOLS_CALL, {"name": "search_issues", "arguments": {"query": "login"}}),
    (Method.TOOLS_CALL, {"name": "get_issue", "arguments": {"id": 1}}),
    (Method.PROMPTS_GET, {"name": "triage_issue", "arguments": {"id": "1"}}),
    (
        Method.TOOLS_CALL,
        {
            "name": "create_issue",
            "arguments": {
                "title": "Flaky upload test",
                "priority": "high",
                "labels": ["bug", "ci"],
            },
        },
    ),
    (
        Method.TOOLS_CALL,
        {"name": "add_comment", "arguments": {"id": 1, "text": "Fix is in review."}},
    ),
    (Method.TOOLS_CALL, {"name": "update_status", "arguments": {"id": 1, "status": "in_progress"}}),
    (Method.RESOURCES_READ, {"uri": "tracker://stats"}),
    (Method.TOOLS_CALL, {"name": "get_issue", "arguments": {"id": 99}}),
]


@dataclass
class WorkloadResult:
    calls: int = 0
    ok: int = 0
    errors: int = 0
    malformed: int = 0
    timeouts: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    wall_ms: float = 0.0
    error_codes: dict[str, int] = field(default_factory=dict)
    disconnected: bool = False

    def to_dict(self) -> JsonObject:
        return {
            "calls": self.calls,
            "ok": self.ok,
            "errors": self.errors,
            "malformed": self.malformed,
            "timeouts": self.timeouts,
            "wall_ms": round(self.wall_ms, 3),
            "error_codes": self.error_codes,
            "disconnected": self.disconnected,
        }


def run_workload(client: StdioClient, rounds: int = 1) -> WorkloadResult:
    """Initialise, then run WORKLOAD `rounds` times, tolerating every kind of failure."""
    result = WorkloadResult()
    start = time.perf_counter()
    steps: list[tuple[str, JsonObject | None]] = [(Method.INITIALIZE, None)]
    steps += WORKLOAD * rounds
    for method, params in steps:
        result.calls += 1
        t0 = time.perf_counter()
        try:
            if method == Method.INITIALIZE:
                response = client.initialize()
            else:
                response = client.request(method, params)
        except MalformedResponse:
            result.malformed += 1
            result.errors += 1
            continue
        except TimeoutError:
            result.timeouts += 1
            result.errors += 1
            continue
        except ConnectionError:
            result.errors += 1
            result.disconnected = True
            break
        result.latencies_ms.append((time.perf_counter() - t0) * 1000)
        if response_is_error(response):
            result.errors += 1
            code = str(response.get("error", {}).get("code", "isError"))
            result.error_codes[code] = result.error_codes.get(code, 0) + 1
        else:
            result.ok += 1
    result.wall_ms = (time.perf_counter() - start) * 1000
    return result
