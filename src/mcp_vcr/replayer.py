"""Deterministic replay of a cassette as a drop-in stdio MCP server."""

from __future__ import annotations

import copy
import sys
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import IO, Any

from .cassette import Cassette, Interaction
from .chaos import ChaosEngine
from .matcher import Matcher, Strategy
from .protocol import (
    INVALID_REQUEST,
    NO_MATCH,
    PARSE_ERROR,
    JsonObject,
    Method,
    ProtocolError,
    is_notification,
    is_request,
    make_error,
    make_result,
)
from .transport import Framing, MessageReader, MessageWriter


class ReplayMode(StrEnum):
    ORDERED = "ordered"
    UNORDERED = "unordered"


@dataclass
class ReplayStats:
    served: int = 0
    misses: int = 0
    repeats: int = 0
    synthesized: int = 0
    miss_details: list[JsonObject] = field(default_factory=list)


class ReplayEngine:
    """Pure request -> response replay over a cassette.

    * ordered: requests must arrive in recorded order (strict regression testing).
    * unordered: any unused matching interaction is served; once all matches are used
      and ``allow_repeats`` is true, the last match is served again.

    Recorded requests that never got a response are skipped. ``ping`` is always
    answered, even when it was not recorded, because clients send it at arbitrary times.
    """

    def __init__(
        self,
        cassette: Cassette,
        matcher: Matcher | None = None,
        mode: ReplayMode | str = ReplayMode.ORDERED,
        allow_repeats: bool = True,
    ) -> None:
        self.cassette = cassette
        self.matcher = matcher or Matcher()
        self.mode = ReplayMode(mode)
        self.allow_repeats = allow_repeats
        self.interactions: list[Interaction] = [
            i for i in cassette.interactions if i.response is not None
        ]
        self._keys = [self.matcher.key(i.request) for i in self.interactions]
        self._used: set[int] = set()
        self._cursor = 0
        self._last_match: dict[str, int] = {}
        self.stats = ReplayStats()

    @property
    def remaining(self) -> int:
        return len(self.interactions) - len(self._used)

    def handle(self, message: JsonObject) -> JsonObject | None:
        """Return the response for a client message, or None for notifications."""
        if is_notification(message):
            return None
        if not is_request(message):
            return make_error(message.get("id"), INVALID_REQUEST, "Invalid Request")
        found = self.lookup(message)
        if isinstance(found, Interaction):
            self.stats.served += 1
            response = copy.deepcopy(found.response) or {}
            response["id"] = message["id"]
            return response
        if message.get("method") == Method.PING:
            self.stats.synthesized += 1
            return make_result(message["id"], {})
        self.stats.misses += 1
        self.stats.miss_details.append(found)
        return make_error(
            message["id"], NO_MATCH, "mcp-vcr: no recorded interaction matches this request", found
        )

    def lookup(self, request: JsonObject) -> Interaction | JsonObject:
        """Return the matching interaction, or a diagnostic dict on a miss."""
        key = self.matcher.key(request)
        if self.mode is ReplayMode.ORDERED:
            return self._lookup_ordered(request, key)
        return self._lookup_unordered(request, key)

    def _take(self, idx: int, key: str) -> Interaction:
        self._used.add(idx)
        self._last_match[key] = idx
        return self.interactions[idx]

    def _lookup_ordered(self, request: JsonObject, key: str) -> Interaction | JsonObject:
        if self._cursor < len(self.interactions):
            if self._keys[self._cursor] == key:
                idx = self._cursor
                self._cursor += 1
                return self._take(idx, key)
            expected = self.interactions[self._cursor]
            return self._diagnostic(
                request,
                expected=expected,
                hint="requests must arrive in recorded order; use --mode unordered or a looser --match strategy",
            )
        if self.allow_repeats and key in self._last_match:
            self.stats.repeats += 1
            return self.interactions[self._last_match[key]]
        return self._diagnostic(
            request, hint="cassette exhausted: every recorded interaction was already served"
        )

    def _lookup_unordered(self, request: JsonObject, key: str) -> Interaction | JsonObject:
        for idx, candidate in enumerate(self._keys):
            if candidate == key and idx not in self._used:
                return self._take(idx, key)
        if self.allow_repeats and key in self._last_match:
            self.stats.repeats += 1
            return self.interactions[self._last_match[key]]
        return self._diagnostic(
            request, hint="no recorded request is equal under the matching strategy"
        )

    def _diagnostic(
        self, request: JsonObject, expected: Interaction | None = None, hint: str = ""
    ) -> JsonObject:
        data: JsonObject = {
            "strategy": self.matcher.strategy.value,
            "mode": self.mode.value,
            "received": {"method": request.get("method"), "params": request.get("params")},
            "hint": hint,
        }
        if expected is not None:
            data["expected"] = {
                "index": expected.index,
                "method": expected.request.get("method"),
                "params": expected.request.get("params"),
            }
            data["differences"] = self.matcher.explain(expected.request, request)
        else:
            loose = Matcher(Strategy.METHOD_AND_TOOL)
            near = [i for i in self.interactions if loose.matches(i.request, request)][:3]
            data["closest"] = [
                {"index": i.index, "differences": self.matcher.explain(i.request, request)}
                for i in near
            ]
        return data


class ReplayServer:
    """Serve a ReplayEngine over stdio streams."""

    def __init__(
        self,
        engine: ReplayEngine,
        *,
        realtime: bool = False,
        framing: Framing = Framing.AUTO,
        log: IO[str] | None = None,
        chaos: ChaosEngine | None = None,
    ) -> None:
        self.engine = engine
        self.chaos = chaos
        self.realtime = realtime
        self.framing = framing
        self.log = log if log is not None else sys.stderr

    def respond(self, message: JsonObject, writer: MessageWriter) -> None:
        """Compute and write the reply for one message (hook point for chaos)."""
        response = self.engine.handle(message)
        if response is None:
            return
        self._delay_for(message)
        if self.chaos is None:
            writer.write(response)
            return
        decision = self.chaos.apply(message, response)
        if decision.delay_ms > 0:
            time.sleep(decision.delay_ms / 1000.0)
        writer.write_raw(decision.payload())

    def _delay_for(self, message: JsonObject) -> None:
        if not self.realtime:
            return
        idx = self.engine._last_match.get(self.engine.matcher.key(message))
        if idx is not None:
            time.sleep(self.engine.interactions[idx].latency_ms / 1000.0)

    def serve(self, stdin: IO[bytes], stdout: IO[bytes]) -> ReplayStats:
        reader = MessageReader(stdin)
        writer = MessageWriter(stdout, self.framing)
        writer.follow(reader)
        while True:
            try:
                raw = reader.read_raw()
            except ProtocolError as exc:
                writer.write(make_error(None, exc.code, str(exc)))
                continue
            if raw is None:
                break
            try:
                message: Any = raw.json()
            except ProtocolError:
                writer.write(make_error(None, PARSE_ERROR, "Parse error"))
                continue
            if not isinstance(message, dict):
                writer.write(make_error(None, INVALID_REQUEST, "Invalid Request"))
                continue
            misses = self.engine.stats.misses
            self.respond(message, writer)
            if self.engine.stats.misses > misses:
                detail = self.engine.stats.miss_details[-1]
                print(
                    f"mcp-vcr: unmatched {message.get('method')}: {detail.get('hint')}; "
                    f"differences: {detail.get('differences', detail.get('closest'))}",
                    file=self.log,
                    flush=True,
                )
        return self.engine.stats
