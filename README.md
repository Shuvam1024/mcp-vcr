# mcp-vcr

[![CI](https://github.com/Shuvam1024/mcp-vcr/actions/workflows/ci.yml/badge.svg)](https://github.com/Shuvam1024/mcp-vcr/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![mypy strict](https://img.shields.io/badge/mypy-strict-2a6db2)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Record, replay, break, and diff [Model Context Protocol](https://modelcontextprotocol.io) servers.**

`mcp-vcr` is to MCP what `vcr.py` and Polly.js are to HTTP. It sits between your agent and any stdio MCP server
and gives you:

- 🎙️ **Record:** a transparent proxy that captures every JSON-RPC message with exact latency, payload size and
  a snapshot of the tool schemas. Secrets are scrubbed before anything touches disk.
- ⏯️ **Replay:** a drop-in, offline MCP server that serves a cassette back in microseconds, with exact,
  canonical, method-and-tool and fuzzy matching, plus strict-order or stateful-queue modes.
- 💥 **Chaos:** seeded, reproducible fault injection (latency tails, JSON-RPC errors, timeouts, corrupted
  payloads, rate-limit bursts) to see how your agent copes when tools misbehave.
- 🚦 **Gate:** contract diffing between two recordings. It catches removed tools, new required parameters,
  type changes, response shape drift, new errors, payload bloat and p95 regressions, and fails CI with exit code 1.
- 📊 **Report:** terminal summaries, Markdown PR comments, JUnit XML and a self-contained HTML trace viewer.

Only one runtime dependency (PyYAML). A dependency-free demo MCP server is bundled, so every command below works
right after install.

![Per-call latency and session time: live vs. record proxy vs. replay vs. chaos](docs/assets/latency_and_replay_benchmark.png)

## Why

Tool-calling agents are only as reliable as the tools they call, and MCP servers are hard to test:

| Problem | What mcp-vcr does |
|---|---|
| Tests hit real APIs: slow, flaky, rate-limited, sometimes paid | Record once, replay offline in CI with zero network calls |
| A server upgrade renames a tool or adds a required argument and the agent silently breaks | `mcp-vcr gate` diffs the tool contract and fails the build |
| Nobody tests what the agent does when a tool times out or returns garbage | `mcp-vcr chaos` injects those faults deterministically, from a seed |
| Recordings leak API keys | Redaction of keys, tokens, JWTs and credentials runs on every save |

## Install

```bash
pip install git+https://github.com/Shuvam1024/mcp-vcr
# or, for development
git clone https://github.com/Shuvam1024/mcp-vcr && cd mcp-vcr && pip install -e ".[dev]"
```

## 60-second tour

`mcp-vcr exercise` plays a scripted agent session (initialize, list tools/resources/prompts, 9 tool, prompt
and resource calls) against any server command, so you can try everything without wiring up a real agent.

```bash
# 1. Record a session through the proxy (the client never notices it is there)
mcp-vcr exercise -- mcp-vcr record -o v1.yaml -- mcp-vcr demo-server

# 2. Replay it offline: same answers, no server process, microseconds per call
mcp-vcr exercise -- mcp-vcr replay v1.yaml

# 3. Replay it on a bad day: seeded latency tails, errors, timeouts, corruption, rate limits
mcp-vcr exercise -- mcp-vcr chaos --cassette v1.yaml --profile examples/chaos-profile.yaml --report chaos.json

# 4. "Upgrade" the server and record again
mcp-vcr exercise -- mcp-vcr record -o v2.yaml -- mcp-vcr demo-server --variant v2

# 5. Gate the upgrade like CI would (exit code 1)
mcp-vcr gate v1.yaml v2.yaml --markdown gate.md --junit gate.xml

# 6. Open the HTML trace viewer
mcp-vcr report v2.yaml --baseline v1.yaml --chaos-report chaos.json -o report.html
```

Step 5 prints:

```text
Schema changes
  [BREAKING] add_comment: tool 'add_comment' was removed
  [ok] assign_issue: tool 'assign_issue' was added
  [BREAKING] get_issue: parameter 'id' type integer -> string
  [BREAKING] search_issues: new required parameter 'project'
New errors
  tools/call:add_comment x1: -32602: Invalid params: "unknown tool 'add_comment'"
  tools/call:search_issues x1: isError: project is required
Response shape drift
  tools/call:list_issues
    - $.structuredContent.issues[].id: num
    + $.structuredContent.items[].id: num
    + $.structuredContent.total: num
    ...

Gate FAILED
  FAIL breaking_schema_changes  add_comment: tool 'add_comment' was removed; get_issue: ...
  FAIL new_errors               tools/call:add_comment (-32602: ...); tools/call:search_issues (...)
  skip response_shape_drift     tools/call:create_issue, tools/call:get_issue, tools/call:list_issues
  pass p95_latency              39.25 -> 45.82 ms (+16.7%, limit +25%)
  pass payload_size             mean 422 -> 481 B (+14.1%, limit +50%)
```

## Use it with a real MCP server

Anywhere an MCP client launches a server command, put `mcp-vcr record` in front of it. For example, in a
client's `mcpServers` configuration:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "mcp-vcr",
      "args": ["record", "-o", "cassettes/filesystem.yaml", "--",
               "npx", "-y", "@modelcontextprotocol/server-filesystem", "/path/to/project"]
    }
  }
}
```

Use the agent normally; the cassette is written when the client disconnects (or sends SIGTERM). Then point
your tests at the replay server instead of the real one:

```json
{ "command": "mcp-vcr", "args": ["replay", "cassettes/filesystem.yaml", "--strict"] }
```

Both newline-delimited JSON (the MCP stdio standard) and `Content-Length` framed JSON-RPC are detected
automatically, per message, on both sides of the proxy.

### From Python

```python
import sys
from mcp_vcr.client import StdioClient

REPLAY = [sys.executable, "-m", "mcp_vcr", "replay", "cassettes/filesystem.yaml"]


def test_agent_reads_the_readme():
    with StdioClient(REPLAY) as mcp:
        mcp.initialize()
        result = mcp.call_tool("read_file", {"path": "README.md"})
        assert not result["result"].get("isError")
```

The engines are plain classes too (`Cassette`, `ReplayEngine`, `ChaosEngine`, `diff_cassettes`, `evaluate`),
so you can embed them in your own harness.

## Replay matching

| `--match` | A request matches when... | Good for |
|---|---|---|
| `exact` | method and params are byte-identical (key order matters) | protocol conformance tests |
| `canonical` *(default)* | method and params are equal ignoring key order | most regression tests |
| `method_and_tool` | method and tool name / prompt name / resource URI match | smoke tests, LLM-generated arguments |
| `fuzzy` | canonical after dropping `--ignore` paths and normalising UUIDs and ISO timestamps | requests with ids, nonces, clocks |

`--mode ordered` (default) requires the recorded call order; `--mode unordered` serves any unused match and
handles repeated stateful calls as a queue (first `get_issue(1)` gets the first recorded answer, the second
gets the second). Unmatched requests get a JSON-RPC `-32099` error whose `data` says exactly what differed:

```json
{"code": -32099, "message": "mcp-vcr: no recorded interaction matches this request",
 "data": {"strategy": "canonical", "mode": "ordered",
          "expected": {"index": 5, "method": "tools/call", "params": {"name": "get_issue", "arguments": {"id": 1}}},
          "differences": ["params.arguments.id: expected 1, got 2"],
          "hint": "requests must arrive in recorded order; use --mode unordered or a looser --match strategy"}}
```

## Chaos profiles

```yaml
seed: 42
latency: {mode: lognormal, median_ms: 80, sigma: 0.9}   # or fixed / uniform
errors:
  - {code: -32603, rate: 0.05}                           # internal error
  - {code: -32029, rate: 0.10, tools: [search_issues]}   # rate limited, one tool only
timeouts: {rate: 0.03, after_ms: 1500}                   # -32001 after a delay
corruption: {rate: 0.05, kinds: [truncate, drop_field, wrong_type]}
rate_limit: {after_calls: 20, burst: 3}                  # calls 21-23 fail, then the window resets
exclude_methods: [initialize]
```

Or inline: `mcp-vcr chaos --cassette v1.yaml --seed 7 --latency uniform:10:300 --error -32603:0.1 --corrupt-rate 0.05`.
Add `-- <server command>` instead of `--cassette` to inject faults into **live** traffic (the cassette, if you
pass `-o`, still records the true responses). Every rule draws from its own seeded stream, so the same seed
always produces the same faults and adding a rule never reshuffles the others. The `--report` file lists
every injected fault for reproduction.

## CI regression gate

```yaml
# .github/workflows/mcp-contract.yml
- run: pip install git+https://github.com/Shuvam1024/mcp-vcr
- name: Record the candidate server
  run: mcp-vcr exercise -- mcp-vcr record -o candidate.yaml -- ./run-my-server.sh
- name: Gate against the committed baseline
  run: mcp-vcr gate cassettes/baseline.yaml candidate.yaml --config examples/gate.yaml \
         --markdown gate.md --junit gate.xml --html report.html
- if: always()
  run: cat gate.md >> "$GITHUB_STEP_SUMMARY"
```

| Setting | Default | Meaning |
|---|---|---|
| `fail_on_breaking_schema` | `true` | removed tool, new or newly required parameter, type change, removed enum value, removed parameter |
| `fail_on_new_errors` | `true` | an endpoint that succeeded in the baseline errors in the candidate |
| `fail_on_shape_drift` | `false` | result fields added, removed or retyped (always reported) |
| `max_p95_regression_pct` | `25` | allowed growth of overall p95 latency |
| `max_p50_regression_pct` | off | allowed growth of overall p50 latency |
| `max_payload_growth_pct` | `50` | allowed growth of mean response size |
| `min_latency_ms_for_regression` | `1.0` | latency below this is treated as noise |

This repository's own CI runs exactly this flow against the demo server: it asserts the gate passes on v1
and fails on v2, and posts the Markdown table to the job summary.

## Trace timeline and reports

`mcp-vcr report` writes one self-contained HTML file (no CDN, works offline) with a waterfall timeline,
chaos fault markers, a click-to-inspect request/response viewer, per-endpoint stats, and the diff and gate
results. The same data rendered with matplotlib from the bundled demo:

![Trace timelines of the v1 baseline and the breaking v2 candidate](docs/assets/trace_timeline_preview.png)

## Benchmark

Measured with `python scripts/benchmark.py` (5 sessions × 37 MCP calls per mode, demo server with ~40 ms
simulated tool latency; raw numbers in [`docs/assets/benchmark_results.json`](docs/assets/benchmark_results.json)):

| Mode | p50 per call | p95 per call | Median session |
|---|---:|---:|---:|
| live server | 25.73 ms | 58.18 ms | 854 ms |
| through the record proxy | 25.89 ms | 69.01 ms | 923 ms |
| replay | **0.08 ms** | **0.20 ms** | 139 ms\* |
| replay + example chaos profile | 66.63 ms | 1384.73 ms | 7469 ms |

\* Replay session time is dominated by Python interpreter start-up; per call, replay is about 300× faster
than the live server. The proxy adds about 0.2 ms at p50.

## Cassettes

Cassettes are ordered, diff-friendly YAML (or JSON by extension), so re-recording produces a reviewable PR diff:

```yaml
version: 1
metadata: {name: demo-v1, protocol_version: '2025-06-18', server_info: {name: demo-tracker, version: 1.0.0}, redactions: 0}
tools: [...]            # tools/list snapshot used for schema diffs
interactions:
- index: 5
  method: tools/call
  tool: search_issues
  request: {jsonrpc: '2.0', id: 6, method: tools/call, params: {name: search_issues, arguments: {query: login}}}
  response: {jsonrpc: '2.0', id: 6, result: {content: [...], structuredContent: {...}, isError: false}}
  latency_ms: 22.221
  timestamp: '2026-12-28T09:55:07.319471+00:00'
  error: false
  request_bytes: 110
  response_bytes: 374
notifications: [...]    # one-way messages in arrival order
```

Redaction runs on every save: bearer tokens, OpenAI / Anthropic / GitHub / Slack / AWS keys, JWTs, PEM private
keys, and values of keys like `api_key`, `token`, `secret`, `password`, `authorization`, `cookie`. Add your
own with `--redact-key` and `--redact-pattern`. Example cassettes live in [`examples/cassettes`](examples/cassettes).

## Commands

| Command | Purpose |
|---|---|
| `mcp-vcr record -o FILE -- CMD...` | proxy a stdio server and record a cassette |
| `mcp-vcr replay FILE` | serve a cassette as an offline stdio MCP server |
| `mcp-vcr chaos [--cassette FILE \| -- CMD...]` | replay or proxy with seeded fault injection |
| `mcp-vcr diff BASE CAND` | contract diff (`--format text\|markdown\|json`) |
| `mcp-vcr gate BASE CAND` | CI gate: exit 1 on violations; Markdown, JUnit, JSON, HTML outputs |
| `mcp-vcr report FILE` | self-contained HTML trace report |
| `mcp-vcr info FILE` | cassette summary |
| `mcp-vcr exercise -- CMD...` | run the scripted demo agent session against a server |
| `mcp-vcr demo-server [--variant v2]` | the bundled issue-tracker MCP server |

## Repository layout

| Path | What's there |
|---|---|
| [`src/mcp_vcr/`](src/mcp_vcr) | The library and CLI. `recorder.py` is the record proxy, `replayer.py` and `matcher.py` do offline replay, `chaos.py` injects faults, `diff.py` and `gate.py` compare contracts, `report.py` renders reports, and `demo_server.py` is the bundled demo server |
| [`examples/`](examples) | Cassettes recorded from the demo server's v1 and v2 contracts, the [chaos profile](examples/chaos-profile.yaml) and the [gate config](examples/gate.yaml) used above |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Design reference: framing, cassette schema, matching, chaos determinism, diff rules |
| [`docs/assets/`](docs/assets) | Benchmark figures and the raw [benchmark numbers](docs/assets/benchmark_results.json) |
| [`scripts/benchmark.py`](scripts/benchmark.py) | Regenerates the benchmark figures and numbers |
| [`tests/`](tests) | Unit tests per module plus end-to-end tests that run real `mcp-vcr` subprocesses over stdio |
| [`CHANGELOG.md`](CHANGELOG.md) | Release notes |

## Design

The design is documented in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): module boundaries, the framing
detector, cassette schema, matching semantics, chaos determinism, diff rules and the testing strategy. In short:

```text
protocol.py / transport.py   typed JSON-RPC + MCP models, ndjson & Content-Length framing
cassette.py / redaction.py   storage format, secret scrubbing on every save
recorder.py                  two-thread transparent proxy, latency + byte accounting
matcher.py / replayer.py     pure ReplayEngine + stdio ReplayServer
chaos.py                     ChaosProfile -> seeded ChaosEngine -> ChaosReport
diff.py / gate.py / report.py  contract diff, thresholds, renderers
client.py / demo_server.py / cli.py
```

## Development

```bash
pip install -e ".[dev,figures]"
ruff check . && ruff format --check . && mypy src && pytest
python scripts/benchmark.py   # regenerates docs/assets
```

The suite has unit tests for every module plus end-to-end tests that run real `mcp-vcr` subprocesses over stdio.

## Roadmap

- Streamable HTTP and SSE transports
- pytest plugin with a `@use_cassette` marker
- Cassette merge and prune commands
- Semantic diff of tool descriptions

## License

[MIT](LICENSE) © 2026 Shuvam Mukherjee
