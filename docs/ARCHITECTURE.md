# mcp-vcr architecture

This document is the design reference for `mcp-vcr`. It describes the problem, the
goals and non-goals, the module layout, the data formats, and the main control flows.
Code should follow this document; when the two disagree, the document is updated in
the same change as the code.

## 1. Problem

Tool-calling agents talk to tools through MCP servers: JSON-RPC 2.0 over stdio (or HTTP).
Testing that stack is painful:

* **Non-determinism and cost.** Real servers call real APIs. Tests are slow, flaky,
  rate-limited, and sometimes cost money per run.
* **Silent contract drift.** A server upgrade renames a tool, adds a required
  argument, or changes a result shape. The agent's prompts and parsers break, and
  nobody notices until production.
* **Untested failure paths.** Agents are rarely exercised against slow tools,
  rate limits, malformed payloads, or timeouts, which are exactly the conditions
  they meet in the wild.

HTTP has solved the first problem for years with `vcr.py`, Polly.js and friends.
`mcp-vcr` brings the same idea to MCP, and adds chaos testing and a contract gate on top.

## 2. Goals and non-goals

Goals

1. **Transparent recording.** Sit between any MCP client and any stdio MCP server
   without either side noticing, and capture every message with timing and size.
2. **Deterministic replay.** Serve a recorded session back as a drop-in stdio MCP
   server, offline, in milliseconds, with predictable matching rules.
3. **Safe cassettes.** Secrets never reach disk: redaction runs before every write.
4. **Reproducible chaos.** Every injected fault is derived from a seed and logged, so
   any failure an agent hits under chaos can be replayed exactly.
5. **Contract gate for CI.** Compare a baseline cassette with a candidate and fail the
   build on breaking schema changes, new errors, payload bloat or latency regressions.
6. **Zero-friction demo.** `pip install` then run every command against a bundled,
   dependency-free MCP server.

Non-goals (for v0.1)

* HTTP/SSE and Streamable HTTP transports (the transport layer is isolated so they can
  be added later).
* Acting as a full MCP SDK. `mcp-vcr` only understands as much of MCP as it needs to
  record, match and diff.
* Semantic (LLM-based) comparison of results. Drift detection is structural.

## 3. High-level view

```
                    record                                   replay
 ┌────────┐ stdio ┌─────────────────┐ stdio ┌──────────┐     ┌────────┐ stdio ┌──────────────────┐
 │ client │◀────▶│ RecordProxy      │◀────▶│ real MCP │     │ client │◀────▶│ ReplayServer      │
 │ (agent)│       │  + Redactor      │       │  server  │     │ (agent)│       │  + Matcher        │
 └────────┘       │  + ChaosEngine?  │       └──────────┘     └────────┘       │  + ChaosEngine?   │
                  └───────┬─────────┘                                         └────────┬─────────┘
                          ▼ cassette.yaml                                              ▲
                  ┌─────────────────┐   diff / gate / report   ┌─────────────────┐     │
                  │ baseline.yaml   │─────────────────────────▶│ DiffResult       │─────┘
                  │ candidate.yaml  │                          │ GateResult       │──▶ terminal, Markdown,
                  └─────────────────┘                          └─────────────────┘    JUnit XML, HTML
```

## 4. Module layout

All code lives in `src/mcp_vcr`. Dependencies point downwards only; nothing imports
`cli`.

| Layer | Module | Responsibility |
|---|---|---|
| Protocol | `protocol.py` | Typed JSON-RPC 2.0 messages (`Request`, `Notification`, `Response`, `ErrorObject`), parsing and validation, MCP method constants, helpers such as `tool_name()` and `endpoint_key()`. |
| Transport | `transport.py` | Framing: newline-delimited JSON (MCP stdio standard) and `Content-Length` headers (LSP style). `MessageReader` auto-detects framing per message; `MessageWriter` writes in a chosen framing and can emit raw (corrupted) bytes for chaos. |
| Storage | `redaction.py` | Secret detection and scrubbing for values and keys, plus user rules. |
| | `cassette.py` | `Cassette` and `Interaction` models, YAML/JSON load and save, tools snapshot, summary statistics. |
| Engines | `recorder.py` | `RecordProxy`: spawns the server, pumps both directions on two threads, pairs responses with requests by id, measures latency and bytes, optionally applies chaos to live traffic. |
| | `matcher.py` | Matching strategies `exact`, `canonical`, `method_and_tool`, `fuzzy`. |
| | `replayer.py` | `ReplayEngine` (pure: request in, response out) and `ReplayServer` (stdio loop around the engine). Ordered and unordered modes. |
| | `chaos.py` | `ChaosProfile` (declarative), `ChaosEngine` (seeded decisions), `ChaosReport` (audit log). |
| Analysis | `diff.py` | Schema, response shape, error, payload and latency comparison of two cassettes. |
| | `gate.py` | Threshold configuration and pass/fail evaluation of a `DiffResult`. |
| | `report.py` | Renderers: terminal text, Markdown, JUnit XML, self-contained HTML timeline. |
| Tools | `client.py` | Minimal stdio MCP client used by `exercise`, the benchmarks and the tests. |
| | `demo_server.py` | Dependency-free issue-tracker MCP server with tools, resources and prompts, in two contract versions. |
| | `cli.py` | `argparse` front end for every command. |

Design rules:

* **Pure cores, thin I/O shells.** `ReplayEngine`, `ChaosEngine`, `diff` and `gate`
  are plain functions/classes over dicts, so they are unit-testable without processes.
  `RecordProxy` and `ReplayServer` only add streams and threads.
* **Dicts on the wire, dataclasses at the edges.** Messages are kept as the exact
  JSON objects received (so nothing is lost or reordered when proxying) and parsed into
  typed models when logic needs them.
* **Only runtime dependency is PyYAML.** The demo server uses the standard library only.

## 5. Transport and framing

MCP's stdio transport sends one JSON object per line. Some servers and older tooling use
LSP-style framing:

```
Content-Length: 52\r\n
\r\n
{"jsonrpc":"2.0","id":1,"method":"tools/list"}
```

`MessageReader.read()` reads one line. If it starts with `Content-Length:` it parses the
remaining headers up to the blank line and then reads exactly that many bytes; otherwise
the line itself is the JSON payload. Blank lines are skipped. The framing seen is exposed
as `reader.framing` so a proxy can answer each peer in the framing that peer speaks.
Writers are guarded by a lock so two threads never interleave frames.

## 6. Cassette format (version 1)

Cassettes are YAML by default (`.yaml`/`.yml`) or JSON (`.json`), chosen by extension.
Both are deterministic: keys keep insertion order, so re-recording the same session
produces a small, reviewable diff.

```yaml
version: 1
metadata:
  name: demo-v1
  recorded_at: '2026-12-28T09:00:00+00:00'
  mcp_vcr_version: 0.1.0
  server_command: [python, -m, mcp_vcr.demo_server]
  framing: ndjson
  protocol_version: '2025-06-18'
  server_info: {name: demo-tracker, version: 1.0.0}
  redactions: 2
tools:                     # snapshot of the last tools/list result
  - name: create_issue
    inputSchema: {...}
interactions:
  - index: 0
    method: tools/call
    tool: create_issue     # null unless tools/call or prompts/get
    request: {jsonrpc: '2.0', id: 3, method: tools/call, params: {...}}
    response: {jsonrpc: '2.0', id: 3, result: {...}}
    latency_ms: 12.731
    timestamp: '2026-12-28T09:00:00.120000+00:00'
    error: false           # JSON-RPC error or MCP isError result
    request_bytes: 141
    response_bytes: 388
notifications:             # one-way messages, in arrival order
  - direction: client_to_server
    message: {jsonrpc: '2.0', method: notifications/initialized}
    timestamp: ...
```

`error` is true when the response has a JSON-RPC `error` member **or** a successful
`tools/call` result with `isError: true` (MCP's in-band tool failure).

## 7. Redaction pipeline

`Redactor.redact(obj)` walks the structure and returns a scrubbed deep copy plus a count.
Two kinds of rule run on every value:

1. **Key rules.** If a mapping key matches (case-insensitive) `api_key`, `apikey`,
   `token`, `access_token`, `secret`, `client_secret`, `password`,
   `authorization`, `cookie` or a user-supplied key, the whole value becomes
   `[REDACTED:<key>]`.
2. **Value rules.** Regexes over every string: `Bearer <token>`, OpenAI (`sk-...`,
   `sk-proj-...`), Anthropic (`sk-ant-...`), GitHub (`ghp_`, `gho_`, `ghs_`,
   `github_pat_`), AWS access key ids (`AKIA...`), Slack tokens, JWTs, plus
   user-supplied patterns. Matches are replaced with `[REDACTED:<rule>]`, leaving the
   rest of the string readable.

Redaction runs inside `Cassette.save()` by default, so even a cassette built by hand
through the Python API cannot be written with a known secret pattern in it. Replay never
needs the original secret: matching ignores redacted fields because both sides of the
comparison are redacted the same way.

## 8. Recording flow

```
client stdin ──▶ [pump C→S] ──▶ server stdin        pending = {id: (request, t0)}
client stdout ◀── [pump S→C] ◀── server stdout       on response: latency = now - t0
```

* Requests from the client are timestamped with `time.perf_counter()` when read and
  forwarded unchanged.
* Responses are paired with pending requests by `id`; the pair becomes an
  `Interaction` in **request order** (index assigned when the request is seen).
* Notifications and server-initiated requests are forwarded and stored in
  `notifications`.
* When the client closes stdin, the proxy closes the server's stdin, waits for the
  server to exit (with a grace timeout, then terminates it), redacts, and saves.
  Requests that never got a response are saved with `response: null`.
* Each side is answered in the framing it used. The server framing can be forced with
  `--server-framing` for servers that only speak one.

## 9. Replay and matching

`ReplayEngine.handle(request) -> response | None`:

1. Notifications return `None` (nothing to send).
2. The matcher computes a comparable form of the incoming request.
3. **Ordered mode** (default): the next unused interaction must match. This enforces
   that the agent makes the same calls in the same order, which is what a regression
   test usually wants.
4. **Unordered mode**: the first unused matching interaction is used; when all matches
   are used and `allow_repeats` is on, the last match is served again (stateless tools).
5. The response is copied with the incoming request's `id`.
6. No match produces a JSON-RPC error `-32099` (`mcp-vcr: no recorded interaction
   matches`) with `data` containing the strategy, the received request, the expected
   request (ordered mode) or the closest candidates (unordered mode), and a hint.

Matching strategies:

| Strategy | Compares |
|---|---|
| `exact` | `method` and `params` byte-for-byte after JSON serialisation (key order matters). |
| `canonical` | `method` and `params` after sorting keys recursively. Default. |
| `method_and_tool` | `method` plus tool name (`tools/call`), prompt name (`prompts/get`) or resource URI (`resources/read`). |
| `fuzzy` | Like `canonical` but drops configured ignore paths (`params.arguments.request_id`, `*` matches one level) and bare keys (`timestamp`, dropped at any depth) and normalises values that look like UUIDs or ISO-8601 timestamps. |

The `id` and `jsonrpc` fields never participate in matching. `initialize` is matched
like any other request; MCP clients send it first, so ordered mode works naturally.
Recorded requests that never received a response are skipped, and an unrecorded
`ping` is always answered with an empty result because clients send it at any time.

## 10. Chaos engine

A `ChaosProfile` is declarative (YAML/JSON or CLI flags):

```yaml
seed: 42
latency: {mode: lognormal, median_ms: 80, sigma: 0.9, probability: 1.0}
errors:
  - {code: -32603, rate: 0.05, message: Internal error}
  - {code: -32029, rate: 0.02, message: Rate limited, methods: [tools/call]}
timeouts: {rate: 0.02, after_ms: 1500}
corruption: {rate: 0.03, kinds: [truncate, drop_field, wrong_type]}
rate_limit: {after_calls: 20, burst: 5, code: -32029}
exclude_methods: [initialize]
```

`ChaosEngine.apply(request, response) -> ChaosDecision` is a pure, seeded function.
Decision order per request, each with its own draw so adding a rule does not shift the
draws of others:

1. Excluded methods pass through untouched.
2. **Rate-limit burst**: after `after_calls` eligible calls, the next `burst` calls fail
   with `code` (models a quota window).
3. **Timeout**: response replaced by error `-32001` (MCP request timeout) after
   `after_ms` delay.
4. **Error injection**: first matching rule whose draw hits replaces the response.
5. **Corruption**: `truncate` (raw JSON cut in half, which is invalid on the wire),
   `drop_field` (remove `result`), or `wrong_type` (replace `result.content` with
   a string).
6. **Latency** is added independently of faults: `fixed`, `uniform` or `lognormal`.

Every decision with an effect is appended to a `ChaosReport` (index, method, tool,
fault kind, detail, delay). The same seed and the same request sequence always yield the
same report, which is asserted in tests. Chaos wraps both replay (`mcp-vcr chaos
--cassette`) and live proxying (`mcp-vcr chaos -- <server command>`).

## 11. Diff and gate

`diff_cassettes(baseline, candidate) -> DiffResult`:

* **Schema changes** from the two tool snapshots. Breaking: tool removed, required
  parameter added, parameter type changed, parameter removed, optional parameter made
  required. Non-breaking: tool added, optional parameter added, description changed.
* **Response shape drift.** Each successful result is reduced to its leaf paths and
  types (`$.structuredContent.items[].id: num`, list items share `[]`), merged per
  endpoint key (`method` + tool/prompt/URI). Drift is reported field by field as
  removed, added, or type-changed paths. `tools/list` is exempt because the schema
  diff already covers it.
* **New errors.** Endpoints that succeed in the baseline but error in the candidate.
* **Latency.** p50/p95 overall and per endpoint (linear-interpolated percentiles).
* **Payload size.** Mean response bytes overall and per endpoint.

`GateConfig` (YAML/JSON or flags; defaults in brackets):
`fail_on_breaking_schema` [true], `fail_on_new_errors` [true],
`fail_on_shape_drift` [false], `max_p95_regression_pct` [25],
`max_payload_growth_pct` [50], `min_latency_ms_for_regression` [1.0] (ignore
regressions on sub-millisecond noise). `evaluate(diff, config)` returns named checks
and an overall verdict; the CLI exits `0` on pass and `1` on fail (`2` is reserved
for usage errors).

## 12. Reports

* **Terminal**: compact human summary, colour only when stdout is a TTY.
* **Markdown**: table-based, ready for `gh pr comment --body-file`.
* **JUnit XML**: one test case per gate check, so CI systems show gate results natively.
* **HTML**: one self-contained file (inline CSS/JS, no CDN) with a session timeline
  (one bar per interaction, coloured by status, chaos faults marked), per-endpoint stats
  and an expandable request/response inspector. Diff and gate results are included when
  a baseline is given.

## 13. Error handling

* Invalid JSON from a peer while proxying is forwarded as-is and logged to stderr; the
  proxy never drops traffic because it cannot parse it.
* Replay never crashes on bad input: unparseable lines produce a JSON-RPC `-32700`
  parse error response, invalid requests produce `-32600`.
* All diagnostics go to stderr so stdout stays a clean protocol channel.

## 14. Testing strategy

* Unit tests per module over plain dicts (protocol, framing, redaction, matching, chaos
  determinism, diff rules, gate thresholds, renderers).
* Integration tests that run `ReplayServer` and `RecordProxy` over in-memory pipes.
* End-to-end tests that spawn `mcp-vcr` subprocesses against the demo server:
  record → replay → chaos → diff (v1 vs v2) → gate exit codes → HTML report.
* CI: ruff lint and format check, mypy strict, pytest on Python 3.11 and 3.12.
