# Changelog

## 0.1.0 (2026-12-28)

First release.

- Transparent stdio record proxy with per-call latency, payload sizes and tool schema snapshots.
- Newline-delimited JSON and Content-Length framing, auto-detected per message.
- YAML/JSON cassettes with secret redaction on every save.
- Deterministic replay with exact, canonical, method_and_tool and fuzzy matching; ordered and unordered modes.
- Seeded chaos engine: latency, JSON-RPC errors, timeouts, payload corruption and rate-limit bursts, on replay or live traffic.
- Contract diff (schema, response shape, errors, latency, payload) and a configurable CI gate.
- Terminal, Markdown, JUnit XML and self-contained HTML reports.
- Bundled demo MCP server (two contract versions) and a scripted `exercise` client.
