"""Transparent record proxy between an MCP client and a stdio MCP server."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .cassette import Cassette, Interaction, NotificationRecord, utc_now
from .chaos import ChaosEngine
from .protocol import JsonObject, ProtocolError, is_request, is_response
from .redaction import DEFAULT_REDACTOR, Redactor
from .transport import Framing, MessageReader, MessageWriter, RawMessage


@dataclass
class _Pending:
    index: int
    request: JsonObject
    started: float
    timestamp: str
    size: int


def _log(message: str) -> None:
    print(f"mcp-vcr: {message}", file=sys.stderr, flush=True)


class RecordProxy:
    """Proxy stdio traffic to a server process and record it as a cassette.

    The client side is any pair of binary streams (normally this process's stdin and
    stdout). Traffic is forwarded byte-for-byte; parsing only feeds the recording.
    """

    def __init__(
        self,
        command: Sequence[str],
        output: str | Path | None,
        *,
        client_in: IO[bytes],
        client_out: IO[bytes],
        redactor: Redactor | None = DEFAULT_REDACTOR,
        server_framing: Framing = Framing.AUTO,
        name: str | None = None,
        env: dict[str, str] | None = None,
        shutdown_timeout: float = 5.0,
        chaos: ChaosEngine | None = None,
    ) -> None:
        if not command:
            raise ValueError("a server command is required")
        self.command = list(command)
        self.output = Path(output) if output is not None else None
        self.redactor = redactor
        self.server_framing = server_framing
        self.env = env
        self.shutdown_timeout = shutdown_timeout
        self.chaos = chaos
        self._timers: list[threading.Timer] = []
        self.cassette = Cassette.new(name or (self.output.stem if self.output else "session"))
        self.cassette.metadata["server_command"] = self.command
        self._client_reader = MessageReader(client_in)
        self._client_writer = MessageWriter(client_out, Framing.AUTO)
        self._client_writer.follow(self._client_reader)
        self._pending: dict[Any, _Pending] = {}
        self._lock = threading.Lock()
        self._next_index = 0
        self.proc: subprocess.Popen[bytes] | None = None

    # -- lifecycle ---------------------------------------------------------------------

    def run(self) -> Cassette:
        """Proxy until the client closes its stream, then save and return the cassette."""
        self.proc = subprocess.Popen(
            self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=self.env
        )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        server_writer = MessageWriter(self.proc.stdin, self.server_framing)
        if self.server_framing is Framing.AUTO:
            server_writer.follow(self._client_reader)
        pump = threading.Thread(
            target=self._server_to_client, args=(MessageReader(self.proc.stdout),), daemon=True
        )
        pump.start()
        try:
            self._client_to_server(server_writer)
        finally:
            server_writer.close()
            pump.join(timeout=self.shutdown_timeout)
            for timer in self._timers:
                timer.join(timeout=self.shutdown_timeout)
            self._stop_server()
            self._finalise()
        return self.cassette

    def _stop_server(self) -> None:
        assert self.proc is not None
        try:
            self.proc.wait(timeout=self.shutdown_timeout)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def _finalise(self) -> None:
        with self._lock:
            for pending in self._pending.values():
                self.cassette.add(
                    Interaction.from_exchange(
                        pending.index,
                        pending.request,
                        None,
                        0.0,
                        pending.timestamp,
                        pending.size,
                        0,
                    )
                )
            self._pending.clear()
        self.cassette.sort()
        self.cassette.metadata["framing"] = (self._client_reader.framing or Framing.NDJSON).value
        if self.output is not None:
            self.cassette.save(self.output, self.redactor)
            _log(f"saved {len(self.cassette.interactions)} interactions to {self.output}")

    # -- pumps -------------------------------------------------------------------------

    def _client_to_server(self, server: MessageWriter) -> None:
        while True:
            try:
                raw = self._client_reader.read_raw()
            except ProtocolError as exc:
                _log(f"client framing error: {exc}")
                return
            if raw is None:
                return
            message = self._parse(raw, "client")
            if message is not None:
                if is_request(message):
                    with self._lock:
                        self._pending[message["id"]] = _Pending(
                            self._next_index, message, time.perf_counter(), utc_now(), raw.size
                        )
                        self._next_index += 1
                else:
                    self._note("client_to_server", message)
            try:
                server.write_raw(raw.data)
            except (BrokenPipeError, ValueError, OSError):
                _log("server stdin closed; stopping")
                return

    def _server_to_client(self, reader: MessageReader) -> None:
        while True:
            try:
                raw = reader.read_raw()
            except ProtocolError as exc:
                _log(f"server framing error: {exc}")
                return
            if raw is None:
                return
            received = time.perf_counter()
            message = self._parse(raw, "server")
            pending = None
            if message is not None and is_response(message):
                with self._lock:
                    pending = self._pending.pop(message.get("id"), None)
            if pending is not None and message is not None:
                self.on_response(pending, message, raw, received)
            else:
                if message is not None:
                    self._note("server_to_client", message)
                self._forward(raw.data)

    def on_response(
        self, pending: _Pending, response: JsonObject, raw: RawMessage, received: float
    ) -> None:
        """Record a paired response and forward it to the client."""
        latency = (received - pending.started) * 1000.0
        interaction = Interaction.from_exchange(
            pending.index,
            pending.request,
            response,
            latency,
            pending.timestamp,
            pending.size,
            raw.size,
        )
        with self._lock:
            self.cassette.add(interaction)
        if self.chaos is None:
            self._forward(raw.data)
            return
        # Chaos on live traffic: the cassette keeps the real response, the client gets
        # the faulty one. Delays run on timers so one slow reply never blocks the others.
        decision = self.chaos.apply(pending.request, response)
        if decision.delay_ms > 0:
            timer = threading.Timer(
                decision.delay_ms / 1000.0, self._forward, (decision.payload(),)
            )
            timer.daemon = True
            self._timers.append(timer)
            timer.start()
        else:
            self._forward(decision.payload())

    def _forward(self, data: bytes | str) -> None:
        try:
            self._client_writer.write_raw(data)
        except (BrokenPipeError, ValueError, OSError):
            _log("client stdout closed")

    def _note(self, direction: str, message: JsonObject) -> None:
        with self._lock:
            self.cassette.notifications.append(NotificationRecord(direction, message, utc_now()))

    @staticmethod
    def _parse(raw: RawMessage, side: str) -> JsonObject | None:
        try:
            value = raw.json()
        except ProtocolError:
            _log(f"forwarding unparseable message from {side}")
            return None
        return value if isinstance(value, dict) else None
