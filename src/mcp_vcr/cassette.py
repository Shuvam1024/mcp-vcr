"""Cassette model: an ordered, redacted recording of one MCP session."""

from __future__ import annotations

import json
import os
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import __version__
from .protocol import JsonObject, Method, endpoint_key, response_is_error, tool_name
from .redaction import DEFAULT_REDACTOR, Redactor
from .stats import mean, percentile
from .transport import dumps

CASSETTE_VERSION = 1


class CassetteError(ValueError):
    """Raised for unreadable or incompatible cassette files."""


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def payload_size(obj: Any) -> int:
    return 0 if obj is None else len(dumps(obj).encode("utf-8"))


@dataclass
class Interaction:
    """One request and the response it received."""

    index: int
    method: str
    request: JsonObject
    response: JsonObject | None
    latency_ms: float = 0.0
    timestamp: str = ""
    tool: str | None = None
    error: bool = False
    request_bytes: int = 0
    response_bytes: int = 0

    @classmethod
    def from_exchange(
        cls,
        index: int,
        request: JsonObject,
        response: JsonObject | None,
        latency_ms: float = 0.0,
        timestamp: str | None = None,
        request_bytes: int | None = None,
        response_bytes: int | None = None,
    ) -> Interaction:
        return cls(
            index=index,
            method=str(request.get("method", "")),
            request=request,
            response=response,
            latency_ms=round(latency_ms, 3),
            timestamp=timestamp or utc_now(),
            tool=tool_name(request),
            error=response_is_error(response),
            request_bytes=payload_size(request) if request_bytes is None else request_bytes,
            response_bytes=payload_size(response) if response_bytes is None else response_bytes,
        )

    @property
    def endpoint(self) -> str:
        return endpoint_key(self.request)

    def to_dict(self) -> JsonObject:
        return {
            "index": self.index,
            "method": self.method,
            "tool": self.tool,
            "request": self.request,
            "response": self.response,
            "latency_ms": self.latency_ms,
            "timestamp": self.timestamp,
            "error": self.error,
            "request_bytes": self.request_bytes,
            "response_bytes": self.response_bytes,
        }

    @classmethod
    def from_dict(cls, data: JsonObject) -> Interaction:
        try:
            request = data["request"]
            return cls(
                index=int(data.get("index", 0)),
                method=str(data.get("method") or request.get("method", "")),
                request=request,
                response=data.get("response"),
                latency_ms=float(data.get("latency_ms", 0.0)),
                timestamp=str(data.get("timestamp", "")),
                tool=data.get("tool", tool_name(request)),
                error=bool(data.get("error", response_is_error(data.get("response")))),
                request_bytes=int(data.get("request_bytes", payload_size(request))),
                response_bytes=int(data.get("response_bytes", payload_size(data.get("response")))),
            )
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise CassetteError(f"invalid interaction: {exc}") from exc


@dataclass
class NotificationRecord:
    """A one-way message (notification or server-initiated request)."""

    direction: str  # "client_to_server" | "server_to_client"
    message: JsonObject
    timestamp: str = ""

    def to_dict(self) -> JsonObject:
        return {"direction": self.direction, "message": self.message, "timestamp": self.timestamp}

    @classmethod
    def from_dict(cls, data: JsonObject) -> NotificationRecord:
        return cls(str(data["direction"]), data["message"], str(data.get("timestamp", "")))


@dataclass
class Cassette:
    metadata: JsonObject = field(default_factory=dict)
    interactions: list[Interaction] = field(default_factory=list)
    notifications: list[NotificationRecord] = field(default_factory=list)
    tools: list[JsonObject] | None = None
    version: int = CASSETTE_VERSION

    @classmethod
    def new(cls, name: str = "session", **metadata: Any) -> Cassette:
        meta: JsonObject = {
            "name": name,
            "recorded_at": utc_now(),
            "mcp_vcr_version": __version__,
        }
        meta.update(metadata)
        return cls(metadata=meta)

    # -- building -----------------------------------------------------------------

    def add(self, interaction: Interaction) -> Interaction:
        self.interactions.append(interaction)
        self._observe(interaction)
        return interaction

    def record(
        self, request: JsonObject, response: JsonObject | None, latency_ms: float = 0.0
    ) -> Interaction:
        """Convenience for building cassettes in code and tests."""
        return self.add(
            Interaction.from_exchange(len(self.interactions), request, response, latency_ms)
        )

    def _observe(self, interaction: Interaction) -> None:
        result = (interaction.response or {}).get("result")
        if not isinstance(result, dict):
            return
        if interaction.method == Method.TOOLS_LIST and isinstance(result.get("tools"), list):
            self.tools = list(result["tools"])
        elif interaction.method == Method.INITIALIZE:
            if "protocolVersion" in result:
                self.metadata["protocol_version"] = result["protocolVersion"]
            if isinstance(result.get("serverInfo"), dict):
                self.metadata["server_info"] = result["serverInfo"]

    def sort(self) -> None:
        self.interactions.sort(key=lambda i: i.index)

    # -- analysis -----------------------------------------------------------------

    @property
    def tool_map(self) -> dict[str, JsonObject]:
        return {str(t.get("name")): t for t in self.tools or [] if isinstance(t, dict)}

    def by_endpoint(self) -> dict[str, list[Interaction]]:
        groups: dict[str, list[Interaction]] = defaultdict(list)
        for item in self.interactions:
            groups[item.endpoint].append(item)
        return dict(groups)

    def latencies(self) -> list[float]:
        return [i.latency_ms for i in self.interactions if i.response is not None]

    def summary(self) -> JsonObject:
        lat = self.latencies()
        return {
            "interactions": len(self.interactions),
            "notifications": len(self.notifications),
            "tools": len(self.tools or []),
            "errors": sum(1 for i in self.interactions if i.error),
            "unanswered": sum(1 for i in self.interactions if i.response is None),
            "p50_ms": round(percentile(lat, 50), 3),
            "p95_ms": round(percentile(lat, 95), 3),
            "total_ms": round(sum(lat), 3),
            "mean_response_bytes": round(mean([i.response_bytes for i in self.interactions]), 1),
        }

    # -- serialisation ------------------------------------------------------------

    def to_dict(self) -> JsonObject:
        return {
            "version": self.version,
            "metadata": self.metadata,
            "tools": self.tools,
            "interactions": [i.to_dict() for i in self.interactions],
            "notifications": [n.to_dict() for n in self.notifications],
        }

    @classmethod
    def from_dict(cls, data: Any) -> Cassette:
        if not isinstance(data, dict):
            raise CassetteError("cassette must be a mapping")
        version = data.get("version")
        if version != CASSETTE_VERSION:
            raise CassetteError(f"unsupported cassette version: {version!r}")
        tools = data.get("tools")
        return cls(
            metadata=dict(data.get("metadata") or {}),
            interactions=[Interaction.from_dict(i) for i in data.get("interactions") or []],
            notifications=[
                NotificationRecord.from_dict(n) for n in data.get("notifications") or []
            ],
            tools=list(tools) if isinstance(tools, list) else None,
            version=CASSETTE_VERSION,
        )

    def dumps(self, fmt: str = "yaml", redactor: Redactor | None = DEFAULT_REDACTOR) -> str:
        data = self.to_dict()
        if redactor is not None:
            data, count = redactor.redact(data)
            data["metadata"]["redactions"] = int(self.metadata.get("redactions", 0)) + count
        if fmt == "json":
            return json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        if fmt == "yaml":
            return str(
                yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100, indent=2)
            )
        raise CassetteError(f"unknown cassette format: {fmt}")

    def save(self, path: str | Path, redactor: Redactor | None = DEFAULT_REDACTOR) -> Path:
        """Redact and atomically write the cassette (format chosen by extension)."""
        target = Path(path)
        text = self.dumps(format_for(target), redactor)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".mcp-vcr-", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return target

    @classmethod
    def load(cls, path: str | Path) -> Cassette:
        source = Path(path)
        try:
            text = source.read_text(encoding="utf-8")
        except OSError as exc:
            raise CassetteError(f"cannot read cassette {source}: {exc}") from exc
        try:
            data = json.loads(text) if format_for(source) == "json" else yaml.safe_load(text)
        except (json.JSONDecodeError, yaml.YAMLError) as exc:
            raise CassetteError(f"cannot parse cassette {source}: {exc}") from exc
        return cls.from_dict(data)


def format_for(path: Path) -> str:
    return "json" if path.suffix.lower() == ".json" else "yaml"
