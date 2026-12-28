from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mcp_vcr.transport import Framing, MessageReader, MessageWriter

DEMO = [sys.executable, "-m", "mcp_vcr.demo_server"]


class PipeClient:
    """Talks to an in-process proxy/server through OS pipes."""

    def __init__(self, framing: Framing = Framing.NDJSON) -> None:
        c2s_r, c2s_w = os.pipe()
        s2c_r, s2c_w = os.pipe()
        self.server_in = os.fdopen(c2s_r, "rb")
        self.server_out = os.fdopen(s2c_w, "wb")
        self._w = MessageWriter(os.fdopen(c2s_w, "wb"), framing)
        self._r = MessageReader(os.fdopen(s2c_r, "rb"))
        self._next = 0

    def send(self, method: str, params: dict[str, Any] | None = None, notify: bool = False) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not notify:
            self._next += 1
            msg["id"] = self._next
        if params is not None:
            msg["params"] = params
        self._w.write(msg)

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.send(method, params)
        return self._r.read()

    def read_raw(self) -> Any:
        return self._r.read_raw()

    def close(self) -> None:
        self._w.close()

    @property
    def framing(self) -> Framing | None:
        return self._r.framing


def run_in_thread(target: Any) -> threading.Thread:
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


@pytest.fixture
def pipe_client() -> Iterator[PipeClient]:
    client = PipeClient()
    yield client
    client.close()


@pytest.fixture
def demo_cmd() -> list[str]:
    return list(DEMO)


@pytest.fixture(scope="session")
def recorded_v1(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A real cassette recorded from the v1 demo server with the standard workload."""
    from mcp_vcr.client import StdioClient, run_workload

    path = tmp_path_factory.mktemp("cassettes") / "v1.yaml"
    cmd = [sys.executable, "-m", "mcp_vcr.cli", "record", "-o", str(path), "--", *DEMO]
    with StdioClient(cmd) as client:
        run_workload(client)
    return path


@pytest.fixture(scope="session")
def recorded_v2(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The same workload recorded against the breaking v2 demo server."""
    from mcp_vcr.client import StdioClient, run_workload

    path = tmp_path_factory.mktemp("cassettes") / "v2.yaml"
    server = [sys.executable, "-m", "mcp_vcr.cli", "demo-server", "--variant", "v2"]
    cmd = [sys.executable, "-m", "mcp_vcr.cli", "record", "-o", str(path), "--", *server]
    with StdioClient(cmd) as client:
        run_workload(client)
    return path
