"""A small, dependency-free MCP server: a local issue tracker.

It exists so every mcp-vcr command can be tried right after install, and so the test
suite has a realistic server to record. Two contract versions are available:

* ``v1``: the baseline API.
* ``v2``: a deliberately "upgraded" API with breaking changes (a removed tool, a new
  required parameter, a changed parameter type, a different result shape, larger
  payloads and slower responses) to demonstrate ``mcp-vcr diff`` and ``mcp-vcr gate``.

Run it with ``mcp-vcr demo-server [--variant v2] [--latency-ms 40]``.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import IO, Any

from .protocol import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    JsonObject,
    Method,
    ProtocolError,
    is_request,
    make_error,
    make_result,
)
from .transport import Framing, MessageReader, MessageWriter

PROTOCOL_VERSION = "2025-06-18"
_EPOCH = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
STATUSES = ["open", "in_progress", "closed"]
PRIORITIES = ["low", "medium", "high"]


def _str(desc: str, **extra: Any) -> JsonObject:
    return {"type": "string", "description": desc, **extra}


def _int(desc: str, **extra: Any) -> JsonObject:
    return {"type": "integer", "description": desc, **extra}


def _schema(props: JsonObject, required: list[str]) -> JsonObject:
    return {"type": "object", "properties": props, "required": required}


def tool_definitions(variant: str) -> list[JsonObject]:
    tools: list[JsonObject] = [
        {
            "name": "create_issue",
            "description": "Create a new issue in the tracker.",
            "inputSchema": _schema(
                {
                    "title": _str("Short summary"),
                    "body": _str("Markdown description"),
                    "priority": _str("Priority", enum=PRIORITIES),
                    "labels": {"type": "array", "items": {"type": "string"}},
                },
                ["title"],
            ),
        },
        {
            "name": "list_issues",
            "description": "List issues filtered by status.",
            "inputSchema": _schema(
                {
                    "status": _str("Status filter", enum=[*STATUSES, "all"]),
                    "limit": _int("Maximum number of issues", minimum=1, maximum=100),
                },
                [],
            ),
        },
        {
            "name": "get_issue",
            "description": "Fetch one issue with its comments.",
            "inputSchema": _schema(
                {"id": _str("Issue key, e.g. TRK-3") if variant == "v2" else _int("Issue number")},
                ["id"],
            ),
        },
        {
            "name": "update_status",
            "description": "Move an issue to a new status.",
            "inputSchema": _schema(
                {"id": _int("Issue number"), "status": _str("New status", enum=STATUSES)},
                ["id", "status"],
            ),
        },
        {
            "name": "search_issues",
            "description": "Full-text search over titles and bodies.",
            "inputSchema": _schema(
                {
                    "query": _str("Search text"),
                    "limit": _int("Maximum results"),
                    **({"project": _str("Project key")} if variant == "v2" else {}),
                },
                ["query", "project"] if variant == "v2" else ["query"],
            ),
        },
    ]
    if variant == "v1":
        tools.append(
            {
                "name": "add_comment",
                "description": "Add a comment to an issue.",
                "inputSchema": _schema(
                    {"id": _int("Issue number"), "text": _str("Comment")}, ["id", "text"]
                ),
            }
        )
    else:
        tools.append(
            {
                "name": "assign_issue",
                "description": "Assign an issue to a teammate.",
                "inputSchema": _schema(
                    {"id": _int("Issue number"), "assignee": _str("User")}, ["id", "assignee"]
                ),
            }
        )
    return tools


RESOURCES: list[JsonObject] = [
    {"uri": "tracker://issues", "name": "All issues", "mimeType": "application/json"},
    {"uri": "tracker://stats", "name": "Tracker statistics", "mimeType": "application/json"},
    {"uri": "tracker://readme", "name": "Team workflow guide", "mimeType": "text/markdown"},
]

PROMPTS: list[JsonObject] = [
    {
        "name": "triage_issue",
        "description": "Ask the model to triage one issue.",
        "arguments": [{"name": "id", "description": "Issue number", "required": True}],
    },
    {
        "name": "weekly_summary",
        "description": "Summarise the board for a weekly sync.",
        "arguments": [],
    },
]

README = """# Team workflow
1. New issues start as *open*.
2. Move to *in_progress* when someone picks it up.
3. Close with a comment that links the fix.
"""


class ToolError(Exception):
    """A tool-level failure, reported in-band with isError: true."""


@dataclass
class Issue:
    id: int
    title: str
    body: str = ""
    priority: str = "medium"
    status: str = "open"
    labels: list[str] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    assignee: str | None = None
    created_at: str = ""

    def brief(self, variant: str) -> JsonObject:
        out: JsonObject = {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "priority": self.priority,
        }
        if variant == "v2":
            out.update(
                key=f"TRK-{self.id}", assignee=self.assignee, body=self.body, labels=self.labels
            )
        return out


class Tracker:
    """In-memory state plus MCP method handlers."""

    def __init__(self, variant: str = "v1", latency_ms: float = 0.0, seed: int = 7) -> None:
        if variant not in ("v1", "v2"):
            raise ValueError("variant must be 'v1' or 'v2'")
        self.variant = variant
        self.latency_ms = latency_ms
        self._rng = random.Random(seed)
        self._clock = 0
        self.issues: dict[int, Issue] = {}
        for title, prio, labels in [
            ("Login page times out on slow networks", "high", ["bug", "auth"]),
            ("Add dark mode to settings", "low", ["feature", "ui"]),
            ("Export issues as CSV", "medium", ["feature"]),
            ("Search ignores accented characters", "medium", ["bug", "search"]),
        ]:
            self._create(title, f"Details for: {title}.", prio, labels)
        self.issues[1].comments.append("Reproduced on 3G throttling.")
        self.issues[3].status = "in_progress"

    # -- helpers -------------------------------------------------------------------

    def _now(self) -> str:
        self._clock += 1
        return (_EPOCH + timedelta(minutes=self._clock)).isoformat()

    def _create(self, title: str, body: str, priority: str, labels: list[str]) -> Issue:
        issue = Issue(
            len(self.issues) + 1, title, body, priority, labels=labels, created_at=self._now()
        )
        self.issues[issue.id] = issue
        return issue

    def _issue(self, raw_id: Any) -> Issue:
        if self.variant == "v2" and isinstance(raw_id, str) and raw_id.upper().startswith("TRK-"):
            raw_id = raw_id[4:]
        try:
            issue_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ToolError(f"invalid issue id: {raw_id!r}") from exc
        if issue_id not in self.issues:
            raise ToolError(f"issue {issue_id} not found")
        return self.issues[issue_id]

    def _simulate_work(self) -> None:
        base = self.latency_ms * (1.6 if self.variant == "v2" else 1.0)
        if base > 0:
            time.sleep(self._rng.lognormvariate(0.0, 0.35) * base / 1000.0)

    # -- MCP handlers ---------------------------------------------------------------

    def handle(self, message: JsonObject) -> JsonObject | None:
        if not is_request(message):
            return None  # notifications need no answer
        rid = message["id"]
        method = message.get("method")
        params = message.get("params") or {}
        handlers: dict[str, Callable[[JsonObject], Any]] = {
            Method.INITIALIZE: self.initialize,
            Method.PING: lambda _p: {},
            Method.TOOLS_LIST: lambda _p: {"tools": tool_definitions(self.variant)},
            Method.TOOLS_CALL: self.call_tool,
            Method.RESOURCES_LIST: lambda _p: {"resources": RESOURCES},
            Method.RESOURCES_READ: self.read_resource,
            Method.PROMPTS_LIST: lambda _p: {"prompts": PROMPTS},
            Method.PROMPTS_GET: self.get_prompt,
        }
        handler = handlers.get(str(method))
        if handler is None:
            return make_error(rid, METHOD_NOT_FOUND, f"Method not found: {method}")
        if not isinstance(params, dict):
            return make_error(rid, INVALID_PARAMS, "params must be an object")
        try:
            return make_result(rid, handler(params))
        except KeyError as exc:
            return make_error(rid, INVALID_PARAMS, f"Invalid params: {exc}")

    def initialize(self, params: JsonObject) -> JsonObject:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": {
                "name": "demo-tracker",
                "version": "2.0.0" if self.variant == "v2" else "1.0.0",
            },
        }

    def call_tool(self, params: JsonObject) -> JsonObject:
        name = params.get("name")
        args = params.get("arguments") or {}
        tools = {t["name"] for t in tool_definitions(self.variant)}
        if name not in tools:
            raise KeyError(f"unknown tool {name!r}")
        self._simulate_work()
        try:
            payload = getattr(self, f"tool_{name}")(args)
        except ToolError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        text = json.dumps(payload, sort_keys=True)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": False,
        }

    def read_resource(self, params: JsonObject) -> JsonObject:
        uri = params["uri"]
        if uri == "tracker://issues":
            text = json.dumps([i.brief(self.variant) for i in self.issues.values()])
        elif uri == "tracker://stats":
            counts = {s: sum(1 for i in self.issues.values() if i.status == s) for s in STATUSES}
            text = json.dumps({"total": len(self.issues), **counts})
        elif uri == "tracker://readme":
            return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": README}]}
        else:
            raise KeyError(f"unknown resource {uri!r}")
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}

    def get_prompt(self, params: JsonObject) -> JsonObject:
        name = params["name"]
        args = params.get("arguments") or {}
        if name == "triage_issue":
            issue = self.issues.get(int(args.get("id", 0)))
            if issue is None:
                raise KeyError("id")
            text = (
                f"Triage issue #{issue.id} '{issue.title}' (priority {issue.priority}). "
                "Suggest labels, a severity and a next step."
            )
        elif name == "weekly_summary":
            text = "Summarise progress: " + "; ".join(
                f"#{i.id} {i.status}" for i in self.issues.values()
            )
        else:
            raise KeyError(f"unknown prompt {name!r}")
        return {
            "description": name,
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }

    # -- tools ---------------------------------------------------------------------

    def tool_create_issue(self, args: JsonObject) -> JsonObject:
        title = str(args.get("title", "")).strip()
        if not title:
            raise ToolError("title is required")
        priority = str(args.get("priority", "medium"))
        if priority not in PRIORITIES:
            raise ToolError(f"priority must be one of {PRIORITIES}")
        issue = self._create(
            title, str(args.get("body", "")), priority, list(args.get("labels", []))
        )
        return {"issue": issue.brief(self.variant), "created_at": issue.created_at}

    def tool_list_issues(self, args: JsonObject) -> JsonObject:
        status = args.get("status", "open")
        limit = int(args.get("limit", 20))
        items = [i for i in self.issues.values() if status == "all" or i.status == status][:limit]
        out: JsonObject = {"issues": [i.brief(self.variant) for i in items]}
        if self.variant == "v2":
            out = {"items": out["issues"], "total": len(items), "page": 1}
        return out

    def tool_get_issue(self, args: JsonObject) -> JsonObject:
        issue = self._issue(args.get("id"))
        return {
            **issue.brief(self.variant),
            "body": issue.body,
            "comments": issue.comments,
            "labels": issue.labels,
        }

    def tool_update_status(self, args: JsonObject) -> JsonObject:
        issue = self._issue(args.get("id"))
        status = args.get("status")
        if status not in STATUSES:
            raise ToolError(f"status must be one of {STATUSES}")
        previous, issue.status = issue.status, str(status)
        return {"id": issue.id, "from": previous, "to": issue.status}

    def tool_search_issues(self, args: JsonObject) -> JsonObject:
        if self.variant == "v2" and not args.get("project"):
            raise ToolError("project is required")
        query = str(args.get("query", "")).lower()
        hits = [
            i for i in self.issues.values() if query in i.title.lower() or query in i.body.lower()
        ]
        return {
            "query": query,
            "hits": [i.brief(self.variant) for i in hits[: int(args.get("limit", 10))]],
        }

    def tool_add_comment(self, args: JsonObject) -> JsonObject:
        issue = self._issue(args.get("id"))
        issue.comments.append(str(args.get("text", "")))
        return {"id": issue.id, "comments": len(issue.comments)}

    def tool_assign_issue(self, args: JsonObject) -> JsonObject:
        issue = self._issue(args.get("id"))
        issue.assignee = str(args.get("assignee"))
        return {"id": issue.id, "assignee": issue.assignee}


def serve(tracker: Tracker, stdin: IO[bytes], stdout: IO[bytes]) -> None:
    """Serve MCP over the given streams until stdin closes."""
    reader = MessageReader(stdin)
    writer = MessageWriter(stdout, Framing.AUTO)
    writer.follow(reader)
    while True:
        try:
            raw = reader.read_raw()
        except ProtocolError as exc:
            writer.write(make_error(None, exc.code, str(exc)))
            continue
        if raw is None:
            return
        try:
            message = raw.json()
        except ProtocolError:
            writer.write(make_error(None, PARSE_ERROR, "Parse error"))
            continue
        if not isinstance(message, dict):
            writer.write(make_error(None, INVALID_REQUEST, "Invalid Request"))
            continue
        response = tracker.handle(message)
        if response is not None:
            writer.write(response)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mcp-vcr demo-server", description=__doc__.splitlines()[0]
    )
    parser.add_argument("--variant", choices=["v1", "v2"], default="v1")
    parser.add_argument(
        "--latency-ms", type=float, default=0.0, help="simulated median tool latency"
    )
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    serve(Tracker(args.variant, args.latency_ms, args.seed), sys.stdin.buffer, sys.stdout.buffer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
