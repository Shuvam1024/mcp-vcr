"""Message framing for stdio MCP traffic.

Two framings are supported on the same stream:

* ndjson: one JSON document per line (the MCP stdio standard).
* content-length: LSP-style `Content-Length: N` headers, a blank line, then N bytes.

`MessageReader` detects the framing of every message independently, so a peer can be
read without configuration. `MessageWriter` writes in one chosen framing.
"""

from __future__ import annotations

import contextlib
import json
import threading
from enum import StrEnum
from typing import IO, Any

from .protocol import PARSE_ERROR, ProtocolError


class Framing(StrEnum):
    NDJSON = "ndjson"
    CONTENT_LENGTH = "content-length"
    AUTO = "auto"


_HEADER_PREFIX = b"content-length:"
MAX_MESSAGE_BYTES = 64 * 1024 * 1024


def dumps(obj: Any) -> str:
    """Compact, single-line JSON as used on the wire."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def encode(payload: str | bytes, framing: Framing) -> bytes:
    """Frame an already-serialised payload."""
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    if framing is Framing.CONTENT_LENGTH:
        return b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data
    if b"\n" in data:
        raise ValueError("ndjson payload must not contain a newline")
    return data + b"\n"


class RawMessage:
    """One framed message as read from a stream, before JSON decoding."""

    __slots__ = ("data", "framing")

    def __init__(self, data: bytes, framing: Framing) -> None:
        self.data = data
        self.framing = framing

    def json(self) -> Any:
        try:
            return json.loads(self.data)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ProtocolError(f"invalid JSON: {exc}", PARSE_ERROR) from exc

    @property
    def size(self) -> int:
        return len(self.data)


class MessageReader:
    """Read framed messages from a binary stream with per-message framing detection."""

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self.framing: Framing | None = None

    def read_raw(self) -> RawMessage | None:
        """Return the next message, or None at end of stream."""
        while True:
            line = self._stream.readline()
            if not line:
                return None
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.lower().startswith(_HEADER_PREFIX):
                msg = self._read_content_length(stripped)
            else:
                msg = RawMessage(stripped, Framing.NDJSON)
            self.framing = msg.framing
            return msg

    def read(self) -> Any | None:
        """Return the next decoded JSON value, or None at end of stream."""
        raw = self.read_raw()
        return None if raw is None else raw.json()

    def _read_content_length(self, first_header: bytes) -> RawMessage:
        length = _parse_length(first_header)
        while True:
            header = self._stream.readline()
            if not header:
                raise ProtocolError("unexpected end of stream inside headers")
            header = header.strip()
            if not header:
                break
            if header.lower().startswith(_HEADER_PREFIX):
                length = _parse_length(header)
        data = self._read_exact(length)
        return RawMessage(data, Framing.CONTENT_LENGTH)

    def _read_exact(self, n: int) -> bytes:
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            chunk = self._stream.read(remaining)
            if not chunk:
                raise ProtocolError("unexpected end of stream inside message body")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def __iter__(self) -> MessageReader:
        return self

    def __next__(self) -> Any:
        value = self.read()
        if value is None:
            raise StopIteration
        return value


def _parse_length(header: bytes) -> int:
    try:
        value = int(header.split(b":", 1)[1].strip())
    except (IndexError, ValueError) as exc:
        raise ProtocolError(f"invalid Content-Length header: {header!r}") from exc
    if value < 0 or value > MAX_MESSAGE_BYTES:
        raise ProtocolError(f"Content-Length out of range: {value}")
    return value


class MessageWriter:
    """Thread-safe framed writer.

    With ``Framing.AUTO`` the writer uses ndjson until ``follow(reader)`` sees the peer
    speak content-length, so replies mirror the framing of whoever is talking to us.
    """

    def __init__(self, stream: IO[bytes], framing: Framing = Framing.NDJSON) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self.framing = framing
        self._follow: MessageReader | None = None

    def follow(self, reader: MessageReader) -> None:
        self._follow = reader

    def effective_framing(self) -> Framing:
        if self.framing is not Framing.AUTO:
            return self.framing
        if self._follow is not None and self._follow.framing is not None:
            return self._follow.framing
        return Framing.NDJSON

    def write(self, obj: Any) -> int:
        return self.write_raw(dumps(obj))

    def write_raw(self, payload: str | bytes) -> int:
        """Write a pre-serialised payload. Returns the payload size in bytes."""
        framing = self.effective_framing()
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        if framing is Framing.NDJSON:
            data = data.replace(b"\n", b" ")
        frame = encode(data, framing)
        with self._lock:
            self._stream.write(frame)
            self._stream.flush()
        return len(data)

    def close(self) -> None:
        with self._lock, contextlib.suppress(OSError, ValueError):
            self._stream.close()
