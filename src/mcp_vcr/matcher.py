"""Request matching strategies used during replay."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .protocol import JsonObject, resource_uri, tool_name


class Strategy(StrEnum):
    EXACT = "exact"
    CANONICAL = "canonical"
    METHOD_AND_TOOL = "method_and_tool"
    FUZZY = "fuzzy"


_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_TS = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)


def _remove_path(node: Any, parts: list[str]) -> None:
    """Remove a dotted path; '*' matches any single key or list index."""
    if not parts:
        return
    head, rest = parts[0], parts[1:]
    if isinstance(node, dict):
        keys = list(node) if head == "*" else [head] if head in node else []
        for key in keys:
            if rest:
                _remove_path(node[key], rest)
            else:
                del node[key]
    elif isinstance(node, list):
        if head == "*":
            indices = list(range(len(node)))
        elif head.isdigit() and int(head) < len(node):
            indices = [int(head)]
        else:
            indices = []
        for idx in reversed(indices):
            if rest:
                _remove_path(node[idx], rest)
            else:
                del node[idx]


def _remove_key_anywhere(node: Any, key: str) -> None:
    if isinstance(node, dict):
        node.pop(key, None)
        for value in node.values():
            _remove_key_anywhere(value, key)
    elif isinstance(node, list):
        for value in node:
            _remove_key_anywhere(value, key)


def _normalise_volatile(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _normalise_volatile(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_normalise_volatile(v) for v in node]
    if isinstance(node, str):
        return _ISO_TS.sub("<timestamp>", _UUID.sub("<uuid>", node))
    return node


def flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested JSON into {dotted.path: leaf} for readable diffs."""
    out: dict[str, Any] = {}
    if isinstance(node, dict) and node:
        for key, value in node.items():
            out.update(flatten(value, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(node, list) and node:
        for i, value in enumerate(node):
            out.update(flatten(value, f"{prefix}.{i}" if prefix else str(i)))
    else:
        out[prefix] = node
    return out


@dataclass(frozen=True)
class Matcher:
    """Turns a request into a comparable key according to a strategy.

    ``ignore`` entries are used by the fuzzy strategy: a dotted path from the request root
    (``params.arguments.request_id``, ``*`` matches one level), or a bare key
    (``timestamp``) that is dropped at any depth.
    """

    strategy: Strategy = Strategy.CANONICAL
    ignore: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def create(
        cls, strategy: str | Strategy = Strategy.CANONICAL, ignore: Iterable[str] = ()
    ) -> Matcher:
        return cls(Strategy(strategy), tuple(ignore))

    def normalise(self, request: JsonObject) -> Any:
        """The part of a request that participates in matching."""
        method = request.get("method")
        if self.strategy is Strategy.METHOD_AND_TOOL:
            return {"method": method, "target": tool_name(request) or resource_uri(request)}
        body: JsonObject = {"method": method, "params": copy.deepcopy(request.get("params"))}
        if self.strategy is Strategy.FUZZY:
            for path in self.ignore:
                if "." in path:
                    _remove_path(body, path.split("."))
                else:
                    _remove_key_anywhere(body["params"], path)
            body = _normalise_volatile(body)
        return body

    def key(self, request: JsonObject) -> str:
        sort = self.strategy is not Strategy.EXACT
        return json.dumps(
            self.normalise(request), sort_keys=sort, separators=(",", ":"), default=str
        )

    def matches(self, recorded: JsonObject, incoming: JsonObject) -> bool:
        return self.key(recorded) == self.key(incoming)

    def explain(self, expected: JsonObject, received: JsonObject, limit: int = 8) -> list[str]:
        """Human-readable differences between two requests under this strategy."""
        a = flatten(self.normalise(expected))
        b = flatten(self.normalise(received))
        diffs: list[str] = []
        for path in sorted(set(a) | set(b)):
            if path not in b:
                diffs.append(f"{path}: missing (expected {a[path]!r})")
            elif path not in a:
                diffs.append(f"{path}: unexpected {b[path]!r}")
            elif a[path] != b[path]:
                diffs.append(f"{path}: expected {a[path]!r}, got {b[path]!r}")
        if (
            not diffs
            and self.strategy is Strategy.EXACT
            and self.key(expected) != self.key(received)
        ):
            diffs.append("params: same content but different key order (strategy 'exact')")
        if len(diffs) > limit:
            diffs = [*diffs[:limit], f"... and {len(diffs) - limit} more"]
        return diffs
