import io
import threading

import pytest

from mcp_vcr.protocol import ProtocolError
from mcp_vcr.transport import Framing, MessageReader, MessageWriter, dumps, encode

MSG = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"q": "héllo"}}


def test_ndjson_roundtrip() -> None:
    buf = io.BytesIO()
    MessageWriter(buf).write(MSG)
    buf.seek(0)
    reader = MessageReader(buf)
    assert reader.read() == MSG
    assert reader.framing is Framing.NDJSON
    assert reader.read() is None


def test_content_length_roundtrip_with_unicode() -> None:
    buf = io.BytesIO()
    MessageWriter(buf, Framing.CONTENT_LENGTH).write(MSG)
    assert buf.getvalue().startswith(b"Content-Length: ")
    buf.seek(0)
    reader = MessageReader(buf)
    assert reader.read() == MSG
    assert reader.framing is Framing.CONTENT_LENGTH


def test_mixed_framings_on_one_stream() -> None:
    stream = encode(dumps({"a": 1}), Framing.NDJSON) + encode(
        dumps({"b": 2}), Framing.CONTENT_LENGTH
    )
    stream += b"\n\n" + encode(dumps({"c": 3}), Framing.NDJSON)
    assert list(MessageReader(io.BytesIO(stream))) == [{"a": 1}, {"b": 2}, {"c": 3}]


def test_extra_headers_are_ignored() -> None:
    body = b'{"x":1}'
    data = b"Content-Length: 7\r\nContent-Type: application/vscode-jsonrpc\r\n\r\n" + body
    assert MessageReader(io.BytesIO(data)).read() == {"x": 1}


def test_truncated_body_raises() -> None:
    with pytest.raises(ProtocolError):
        MessageReader(io.BytesIO(b"Content-Length: 50\r\n\r\n{}")).read()


def test_bad_length_header_raises() -> None:
    with pytest.raises(ProtocolError):
        MessageReader(io.BytesIO(b"Content-Length: abc\r\n\r\n{}")).read()


def test_invalid_json_line_raises_parse_error() -> None:
    reader = MessageReader(io.BytesIO(b"{oops\n"))
    with pytest.raises(ProtocolError):
        reader.read()


def test_raw_message_preserves_bytes() -> None:
    raw = MessageReader(io.BytesIO(b'{"b":1, "a":2}\n')).read_raw()
    assert raw is not None and raw.data == b'{"b":1, "a":2}' and raw.size == 14


def test_writer_auto_follows_reader_framing() -> None:
    reader = MessageReader(io.BytesIO(encode(dumps(MSG), Framing.CONTENT_LENGTH)))
    out = io.BytesIO()
    writer = MessageWriter(out, Framing.AUTO)
    writer.follow(reader)
    assert writer.effective_framing() is Framing.NDJSON
    reader.read()
    writer.write({"ok": True})
    assert out.getvalue().startswith(b"Content-Length:")


def test_ndjson_writer_never_emits_embedded_newlines() -> None:
    out = io.BytesIO()
    MessageWriter(out).write_raw('{"a":\n1}')
    assert out.getvalue().count(b"\n") == 1


def test_writer_is_thread_safe() -> None:
    out = io.BytesIO()
    writer = MessageWriter(out, Framing.CONTENT_LENGTH)

    def spam(n: int) -> None:
        for i in range(200):
            writer.write({"n": n, "i": i, "pad": "x" * 50})

    threads = [threading.Thread(target=spam, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    out.seek(0)
    assert len(list(MessageReader(out))) == 800
