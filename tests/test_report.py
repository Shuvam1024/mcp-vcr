import json
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from mcp_vcr.cassette import Cassette
from mcp_vcr.chaos import ChaosEngine, ChaosProfile, ErrorRule
from mcp_vcr.diff import diff_cassettes
from mcp_vcr.gate import evaluate
from mcp_vcr.report import (
    build_report_data,
    render_cassette_summary,
    render_html,
    render_junit,
    render_markdown,
    render_terminal,
)


@pytest.fixture(scope="module")
def pair(recorded_v1: Path, recorded_v2: Path) -> tuple[Cassette, Cassette]:
    return Cassette.load(recorded_v1), Cassette.load(recorded_v2)


def test_terminal_report(pair: tuple[Cassette, Cassette]) -> None:
    diff = diff_cassettes(*pair)
    text = render_terminal(diff, evaluate(diff))
    assert "BREAKING" in text and "Gate FAILED" in text and "\033[" not in text
    assert "\033[" in render_terminal(diff, evaluate(diff), color=True)


def test_markdown_report(pair: tuple[Cassette, Cassette]) -> None:
    diff = diff_cassettes(*pair)
    md = render_markdown(diff, evaluate(diff))
    assert md.startswith("## mcp-vcr contract gate: ❌ failed")
    assert "| `breaking_schema_changes` | ❌ |" in md and "### Schema changes" in md
    assert "```diff" in md
    clean = render_markdown(diff_cassettes(pair[0], pair[0]))
    assert clean.startswith("## mcp-vcr diff:") and "Schema changes" not in clean


def test_junit_is_valid_xml(pair: tuple[Cassette, Cassette]) -> None:
    gate = evaluate(diff_cassettes(*pair))
    root = ET.fromstring(render_junit(gate))
    suite = root.find("testsuite")
    assert suite is not None and suite.get("tests") == "6"
    assert int(suite.get("failures", "0")) == len(gate.failures) >= 2
    assert len(root.findall(".//failure")) == len(gate.failures)
    assert len(root.findall(".//skipped")) == sum(c.skipped for c in gate.checks)


def test_cassette_summary(pair: tuple[Cassette, Cassette]) -> None:
    text = render_cassette_summary(pair[0])
    assert "13 interactions" in text and "tools/call:get_issue" in text


def test_html_is_self_contained(pair: tuple[Cassette, Cassette]) -> None:
    diff = diff_cassettes(*pair)
    page = render_html(pair[1], diff, evaluate(diff))
    assert page.startswith("<!doctype html>") and "http://" not in page and "https://" not in page
    assert "__DATA__" not in page and page.count("<script") == 2


def test_html_escapes_script_breakout() -> None:
    c = Cassette.new("x")
    c.record(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "</script><b>"}},
        None,
    )
    page = render_html(c)
    data = page.split('type="application/json">')[1].split("</script>")[0]
    assert json.loads(data)["interactions"][0]["endpoint"] == "tools/call:</script><b>"


def test_chaos_faults_map_to_interactions(pair: tuple[Cassette, Cassette]) -> None:
    cassette = pair[0]
    engine = ChaosEngine(ChaosProfile(errors=[ErrorRule(rate=1.0)]))
    for i in cassette.interactions:
        engine.apply(i.request, i.response or {})
    data = build_report_data(cassette, chaos=engine.report.to_dict())
    faults = [i["faults"] for i in data["interactions"]]
    assert faults[0] == [] and all(f and f[0].startswith("error") for f in faults[1:])


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_html_javascript_parses(pair: tuple[Cassette, Cassette], tmp_path: Path) -> None:
    diff = diff_cassettes(*pair)
    page = render_html(
        pair[1], diff, evaluate(diff), {"counts": {"error": 1}, "calls": 1, "events": []}
    )
    script = page.rsplit("<script>", 1)[1].split("</script>")[0]
    (tmp_path / "r.js").write_text(script)
    subprocess.run(["node", "--check", str(tmp_path / "r.js")], check=True)
