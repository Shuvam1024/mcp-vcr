import sys
from pathlib import Path

from mcp_vcr.cassette import Cassette
from mcp_vcr.recorder import RecordProxy
from mcp_vcr.transport import Framing

from .conftest import DEMO, PipeClient, run_in_thread


def make_proxy(client: PipeClient, out: Path | None, **kw: object) -> RecordProxy:
    return RecordProxy(DEMO, out, client_in=client.server_in, client_out=client.server_out, **kw)  # type: ignore[arg-type]


def test_records_session_transparently(tmp_path: Path) -> None:
    client = PipeClient()
    proxy = make_proxy(client, tmp_path / "s.yaml")
    thread = run_in_thread(proxy.run)
    init = client.call("initialize", {"protocolVersion": "2025-06-18"})
    client.send("notifications/initialized", notify=True)
    tools = client.call("tools/list")
    hit = client.call("tools/call", {"name": "get_issue", "arguments": {"id": 1}})
    client.close()
    thread.join(10)
    assert init["result"]["serverInfo"]["name"] == "demo-tracker"
    assert len(tools["result"]["tools"]) == 6 and hit["id"] == 3
    cassette = Cassette.load(tmp_path / "s.yaml")
    assert [i.method for i in cassette.interactions] == ["initialize", "tools/list", "tools/call"]
    assert cassette.tools is not None and len(cassette.tools) == 6
    assert cassette.notifications[0].message["method"] == "notifications/initialized"
    assert cassette.metadata["server_command"] == DEMO and cassette.metadata["framing"] == "ndjson"
    assert all(i.latency_ms > 0 and i.response_bytes > 0 for i in cassette.interactions)


def test_content_length_client_is_answered_in_kind(tmp_path: Path) -> None:
    client = PipeClient(Framing.CONTENT_LENGTH)
    proxy = make_proxy(client, tmp_path / "s.json")
    thread = run_in_thread(proxy.run)
    assert client.call("ping")["result"] == {}
    assert client.framing is Framing.CONTENT_LENGTH
    client.close()
    thread.join(10)
    assert Cassette.load(tmp_path / "s.json").metadata["framing"] == "content-length"


def test_redacts_secrets_in_recording(tmp_path: Path) -> None:
    secret = "sk-" + "proj-" + "q" * 30
    client = PipeClient()
    proxy = make_proxy(client, tmp_path / "s.yaml")
    thread = run_in_thread(proxy.run)
    reply = client.call(
        "tools/call", {"name": "create_issue", "arguments": {"title": f"key {secret}"}}
    )
    client.close()
    thread.join(10)
    assert secret in str(reply)  # the live client still sees real data
    text = (tmp_path / "s.yaml").read_text()
    assert secret not in text and "[REDACTED:openai_key]" in text


def test_unanswered_request_is_kept(tmp_path: Path) -> None:
    client = PipeClient()
    sleeper = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    proxy = RecordProxy(
        sleeper, tmp_path / "s.yaml", client_in=client.server_in, client_out=client.server_out
    )
    thread = run_in_thread(proxy.run)
    client.send("tools/list")
    client.close()
    thread.join(10)
    (only,) = Cassette.load(tmp_path / "s.yaml").interactions
    assert only.response is None and only.method == "tools/list"
