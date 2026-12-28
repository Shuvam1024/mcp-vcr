import io
from pathlib import Path

from mcp_vcr.cassette import Cassette
from mcp_vcr.chaos import ChaosEngine, ChaosProfile, CorruptionSpec, ErrorRule, LatencySpec
from mcp_vcr.recorder import RecordProxy
from mcp_vcr.replayer import ReplayEngine, ReplayServer
from mcp_vcr.transport import MessageReader, MessageWriter

from .conftest import DEMO, PipeClient, run_in_thread


def test_chaos_wraps_replay_server(recorded_v1: Path) -> None:
    cassette = Cassette.load(recorded_v1)
    inp = io.BytesIO()
    writer = MessageWriter(inp)
    for interaction in cassette.interactions:
        writer.write(interaction.request)
    inp.seek(0)
    out = io.BytesIO()
    chaos = ChaosEngine(ChaosProfile(seed=1, errors=[ErrorRule(code=-32603, rate=1.0)]))
    ReplayServer(ReplayEngine(cassette), chaos=chaos, log=io.StringIO()).serve(inp, out)
    out.seek(0)
    replies = list(MessageReader(out))
    assert "result" in replies[0]  # initialize is excluded by default
    assert all(r["error"]["code"] == -32603 for r in replies[1:])
    assert chaos.report.counts()["error"] == len(cassette.interactions) - 1


def test_truncation_reaches_the_wire(recorded_v1: Path) -> None:
    cassette = Cassette.load(recorded_v1)
    inp = io.BytesIO()
    MessageWriter(inp).write(cassette.interactions[0].request)
    MessageWriter(inp).write(cassette.interactions[1].request)
    inp.seek(0)
    out = io.BytesIO()
    chaos = ChaosEngine(ChaosProfile(corruption=CorruptionSpec(rate=1.0, kinds=["truncate"])))
    ReplayServer(ReplayEngine(cassette), chaos=chaos).serve(inp, out)
    lines = out.getvalue().splitlines()
    assert len(lines) == 2 and lines[1].count(b"{") > lines[1].count(b"}")


def test_live_proxy_chaos_keeps_true_responses_in_cassette(tmp_path: Path) -> None:
    client = PipeClient()
    chaos = ChaosEngine(
        ChaosProfile(seed=4, latency=LatencySpec("fixed", ms=30), errors=[ErrorRule(rate=1.0)])
    )
    proxy = RecordProxy(
        DEMO,
        tmp_path / "live.yaml",
        client_in=client.server_in,
        client_out=client.server_out,
        chaos=chaos,
    )
    thread = run_in_thread(proxy.run)
    assert "result" in client.call("initialize", {})
    reply = client.call("tools/list")
    client.close()
    thread.join(10)
    assert reply["error"]["code"] == -32603
    recorded = Cassette.load(tmp_path / "live.yaml")
    assert "result" in (recorded.interactions[1].response or {})
    assert chaos.report.counts() == {"error": 1, "latency": 1}
