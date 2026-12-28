"""End-to-end tests: real subprocesses talking MCP over stdio."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcp_vcr.cassette import Cassette
from mcp_vcr.cli import main
from mcp_vcr.transport import dumps

VCR = [sys.executable, "-m", "mcp_vcr.cli"]
DEMO = [*VCR, "demo-server"]


def run(*args: str, stdin: bytes = b"", timeout: float = 60) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([*VCR, *args], input=stdin, capture_output=True, timeout=timeout)


def exercise(*server: str, rounds: int = 1, framing: str = "ndjson") -> dict[str, object]:
    proc = run("exercise", "--rounds", str(rounds), "--framing", framing, "--", *server)
    assert proc.returncode == 0, proc.stderr.decode()
    result: dict[str, object] = json.loads(proc.stdout)
    return result


def test_record_through_the_proxy_is_transparent(tmp_path: Path) -> None:
    live = exercise(*DEMO)
    recorded = exercise(*VCR, "record", "-o", str(tmp_path / "c.yaml"), "--", *DEMO)
    assert live["ok"] == recorded["ok"] == 12 and live["errors"] == recorded["errors"] == 1
    cassette = Cassette.load(tmp_path / "c.yaml")
    assert len(cassette.interactions) == 13 and cassette.tools is not None


@pytest.mark.parametrize("framing", ["ndjson", "content-length"])
def test_replay_matches_live_results(recorded_v1: Path, framing: str) -> None:
    replayed = exercise(*VCR, "replay", str(recorded_v1), framing=framing)
    assert (
        replayed["ok"] == 12
        and replayed["errors"] == 1
        and replayed["error_codes"] == {"isError": 1}
    )


def test_replay_strict_reports_unmatched(recorded_v1: Path) -> None:
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "nope"}}
    proc = run("replay", str(recorded_v1), "--strict", stdin=(dumps(request) + "\n").encode())
    assert proc.returncode == 1 and b"unmatched tools/call" in proc.stderr
    reply = json.loads(proc.stdout)
    assert (
        reply["error"]["code"] == -32099
        and reply["error"]["data"]["expected"]["method"] == "initialize"
    )


def test_replay_unordered_method_and_tool(recorded_v1: Path) -> None:
    request = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "get_issue", "arguments": {"id": 4}},
    }
    proc = run(
        "replay",
        str(recorded_v1),
        "--mode",
        "unordered",
        "--match",
        "method_and_tool",
        stdin=(dumps(request) + "\n").encode(),
    )
    reply = json.loads(proc.stdout)
    assert proc.returncode == 0 and reply["id"] == 7 and "result" in reply


def test_chaos_on_replay_writes_report(recorded_v1: Path, tmp_path: Path) -> None:
    report = tmp_path / "chaos.json"
    result = exercise(
        *VCR,
        "chaos",
        "--cassette",
        str(recorded_v1),
        "--error",
        "-32603:1.0",
        "--seed",
        "3",
        "--report",
        str(report),
    )
    assert result["ok"] == 1 and result["error_codes"] == {"-32603": 12}
    data = json.loads(report.read_text())
    assert data["counts"] == {"error": 12} and data["calls"] == 12


def test_chaos_profile_is_reproducible(recorded_v1: Path, tmp_path: Path) -> None:
    profile = Path(__file__).resolve().parents[1] / "examples" / "chaos-profile.yaml"
    reports = []
    for n in range(2):
        out = tmp_path / f"r{n}.json"
        exercise(
            *VCR,
            "chaos",
            "--cassette",
            str(recorded_v1),
            "--profile",
            str(profile),
            "--seed",
            "11",
            "--latency",
            "fixed:1",
            "--timeout-ms",
            "5",
            "--report",
            str(out),
            rounds=1,
        )
        reports.append(json.loads(out.read_text())["events"])
    assert reports[0] == reports[1]


def test_chaos_live_proxy_with_truncation(tmp_path: Path) -> None:
    result = exercise(
        *VCR,
        "chaos",
        "--corrupt-rate",
        "1.0",
        "--corrupt-kinds",
        "truncate",
        "--seed",
        "1",
        "-o",
        str(tmp_path / "live.yaml"),
        "--",
        *DEMO,
    )
    assert result["ok"] == 1 and result["malformed"] == 12
    assert len(Cassette.load(tmp_path / "live.yaml").interactions) == 13


def test_diff_formats(recorded_v1: Path, recorded_v2: Path, tmp_path: Path) -> None:
    text = run("diff", str(recorded_v1), str(recorded_v2))
    assert (
        text.returncode == 0
        and b"[BREAKING] add_comment: tool 'add_comment' was removed" in text.stdout
    )
    as_json = run("diff", str(recorded_v1), str(recorded_v2), "--format", "json")
    assert json.loads(as_json.stdout)["schema_changes"]
    md = tmp_path / "d.md"
    assert (
        run(
            "diff", str(recorded_v1), str(recorded_v2), "--format", "markdown", "-o", str(md)
        ).returncode
        == 0
    )
    assert "### Schema changes" in md.read_text()
    assert run("diff", str(recorded_v1), str(recorded_v2), "--exit-code").returncode == 1


def test_gate_pass_and_fail(recorded_v1: Path, recorded_v2: Path, tmp_path: Path) -> None:
    same = run("gate", str(recorded_v1), str(recorded_v1))
    assert same.returncode == 0 and b"Gate PASSED" in same.stdout
    outputs = {k: tmp_path / f"g.{k}" for k in ("md", "xml", "json", "html")}
    fail = run(
        "gate",
        str(recorded_v1),
        str(recorded_v2),
        "--markdown",
        str(outputs["md"]),
        "--junit",
        str(outputs["xml"]),
        "--json",
        str(outputs["json"]),
        "--html",
        str(outputs["html"]),
    )
    assert fail.returncode == 1 and b"Gate FAILED" in fail.stdout
    assert all(p.stat().st_size > 0 for p in outputs.values())
    assert json.loads(outputs["json"].read_text())["gate"]["passed"] is False


def test_gate_thresholds_from_flags_and_config(
    recorded_v1: Path, recorded_v2: Path, tmp_path: Path
) -> None:
    relaxed = run(
        "gate",
        str(recorded_v1),
        str(recorded_v2),
        "--allow-breaking",
        "--allow-new-errors",
        "--max-payload-growth-pct",
        "1000",
        "--min-latency-ms",
        "1e9",
    )
    assert relaxed.returncode == 0, relaxed.stdout.decode()
    cfg = tmp_path / "gate.yaml"
    cfg.write_text(
        "gate:\n  fail_on_breaking_schema: false\n  fail_on_new_errors: false\n"
        "  max_payload_growth_pct: 1000\n  min_latency_ms_for_regression: 1.0e9\n"
        "  fail_on_shape_drift: true\n"
    )
    assert run("gate", str(recorded_v1), str(recorded_v2), "--config", str(cfg)).returncode == 1


def test_report_and_info(recorded_v1: Path, recorded_v2: Path, tmp_path: Path) -> None:
    chaos = tmp_path / "c.json"
    exercise(
        *VCR,
        "chaos",
        "--cassette",
        str(recorded_v2),
        "--error",
        "-32029:0.5",
        "--report",
        str(chaos),
    )
    out = tmp_path / "r.html"
    proc = run(
        "report",
        str(recorded_v2),
        "--baseline",
        str(recorded_v1),
        "--chaos-report",
        str(chaos),
        "-o",
        str(out),
    )
    assert proc.returncode == 0 and b"report written" in proc.stdout
    page = out.read_text()
    assert "Contract diff" in page and '"chaos": {' in page
    info = run("info", str(recorded_v1))
    assert info.returncode == 0 and b"13 interactions" in info.stdout


def test_record_saves_on_sigterm(tmp_path: Path) -> None:
    path = tmp_path / "term.yaml"
    proc = subprocess.Popen(
        [*VCR, "record", "-o", str(path), "--", *DEMO],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n").encode())
    proc.stdin.flush()
    assert b'"tools"' in proc.stdout.readline()
    time.sleep(0.2)
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=20)
    assert len(Cassette.load(path).interactions) == 1


def test_usage_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["record", "-o", str(tmp_path / "x.yaml")]) == 2
    assert main(["exercise"]) == 2
    assert main(["chaos", "--seed", "1"]) == 2
    with pytest.raises(SystemExit) as info:
        main(["info", str(tmp_path / "missing.yaml")])
    assert "cannot read cassette" in str(info.value)
    with pytest.raises(SystemExit):
        main(["--version"])
    assert "mcp-vcr" in capsys.readouterr().out


def test_bad_chaos_flags_fail_cleanly(recorded_v1: Path) -> None:
    proc = run("chaos", "--cassette", str(recorded_v1), "--latency", "sometimes")
    assert proc.returncode != 0 and b"invalid latency spec" in proc.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="posix only")
def test_module_entrypoint() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "mcp_vcr", "--help"], capture_output=True, timeout=30
    )
    assert proc.returncode == 0 and b"record" in proc.stdout and b"gate" in proc.stdout
