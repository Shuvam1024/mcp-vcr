import json
from pathlib import Path

import pytest

from mcp_vcr.cassette import Cassette, CassetteError, Interaction, NotificationRecord


def req(i: int, method: str, **params: object) -> dict[str, object]:
    out: dict[str, object] = {"jsonrpc": "2.0", "id": i, "method": method}
    if params:
        out["params"] = params
    return out


def res(i: int, result: object) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": i, "result": result}


@pytest.fixture
def cassette() -> Cassette:
    c = Cassette.new("unit", server_command=["demo"])
    c.record(
        req(0, "initialize", protocolVersion="2025-06-18"),
        res(0, {"protocolVersion": "2025-06-18", "serverInfo": {"name": "d", "version": "1"}}),
        2.0,
    )
    c.record(req(1, "tools/list"), res(1, {"tools": [{"name": "t", "inputSchema": {}}]}), 4.0)
    c.record(
        req(2, "tools/call", name="t", arguments={}), res(2, {"isError": True, "content": []}), 6.0
    )
    c.notifications.append(
        NotificationRecord(
            "client_to_server", {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
    )
    return c


def test_interaction_derived_fields() -> None:
    i = Interaction.from_exchange(0, req(1, "tools/call", name="x"), res(1, {"ok": 1}), 1.23456)
    assert i.tool == "x" and i.method == "tools/call" and i.endpoint == "tools/call:x"
    assert i.latency_ms == 1.235 and not i.error
    assert i.request_bytes > 0 and i.response_bytes > 0 and i.timestamp


def test_snapshot_and_metadata_observed(cassette: Cassette) -> None:
    assert cassette.tools == [{"name": "t", "inputSchema": {}}]
    assert cassette.metadata["protocol_version"] == "2025-06-18"
    assert cassette.metadata["server_info"]["name"] == "d"
    assert cassette.interactions[2].error is True


def test_summary(cassette: Cassette) -> None:
    s = cassette.summary()
    assert s["interactions"] == 3 and s["errors"] == 1 and s["tools"] == 1
    assert s["p50_ms"] == 4.0 and s["p95_ms"] == pytest.approx(5.8)
    assert s["notifications"] == 1 and s["unanswered"] == 0


@pytest.mark.parametrize("suffix", [".yaml", ".json"])
def test_save_load_roundtrip(cassette: Cassette, tmp_path: Path, suffix: str) -> None:
    path = cassette.save(tmp_path / f"c{suffix}")
    loaded = Cassette.load(path)
    assert [i.to_dict() for i in loaded.interactions] == [
        i.to_dict() for i in cassette.interactions
    ]
    assert loaded.tools == cassette.tools and len(loaded.notifications) == 1
    if suffix == ".json":
        json.loads(path.read_text())


def test_save_redacts_secrets(tmp_path: Path) -> None:
    c = Cassette.new()
    secret = "gh" + "p_" + "Z" * 36
    c.record(req(1, "tools/call", name="gh", arguments={"api_key": "abc", "q": secret}), res(1, {}))
    path = c.save(tmp_path / "c.yaml")
    text = path.read_text()
    assert secret not in text and "abc" not in text
    assert Cassette.load(path).metadata["redactions"] == 2


def test_yaml_is_human_readable_and_ordered(cassette: Cassette, tmp_path: Path) -> None:
    text = cassette.save(tmp_path / "c.yml").read_text()
    assert text.startswith("version: 1\nmetadata:")
    assert text.index("interactions:") < text.index("notifications:")


def test_bad_files_raise(tmp_path: Path) -> None:
    (tmp_path / "v.yaml").write_text("version: 99\n")
    (tmp_path / "broken.json").write_text("{")
    with pytest.raises(CassetteError):
        Cassette.load(tmp_path / "v.yaml")
    with pytest.raises(CassetteError):
        Cassette.load(tmp_path / "broken.json")
    with pytest.raises(CassetteError):
        Cassette.load(tmp_path / "missing.yaml")
    with pytest.raises(CassetteError):
        Cassette.from_dict({"version": 1, "interactions": [{"nope": 1}]})


def test_by_endpoint(cassette: Cassette) -> None:
    groups = cassette.by_endpoint()
    assert set(groups) == {"initialize", "tools/list", "tools/call:t"}
