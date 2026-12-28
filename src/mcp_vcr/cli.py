"""Command line interface for mcp-vcr."""

from __future__ import annotations

import argparse
import json
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

from . import __version__
from .cassette import Cassette, CassetteError
from .chaos import ChaosConfigError, ChaosEngine, ChaosProfile
from .matcher import Matcher, Strategy
from .redaction import Redactor
from .replayer import ReplayEngine, ReplayMode, ReplayServer
from .transport import Framing


def _terminate(_signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(0)


def _split_command(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split ``mcp-vcr <args> -- <server command>``."""
    args = list(argv)
    if "--" in args:
        cut = args.index("--")
        return _join_negative_values(args[:cut]), args[cut + 1 :]
    return _join_negative_values(args), []


def _join_negative_values(args: list[str]) -> list[str]:
    """Let ``--error -32603:0.1`` work: argparse would read the value as an option."""
    out: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--error" and i + 1 < len(args) and args[i + 1].startswith("-"):
            out.append(f"--error={args[i + 1]}")
            i += 2
        else:
            out.append(args[i])
            i += 1
    return out


def cmd_record(args: argparse.Namespace, command: list[str]) -> int:
    from .recorder import RecordProxy

    if not command:
        print("mcp-vcr record: missing server command after --", file=sys.stderr)
        return 2
    redactor = None if args.no_redact else Redactor(args.redact_key, args.redact_pattern)
    proxy = RecordProxy(
        command,
        args.output,
        client_in=sys.stdin.buffer,
        client_out=sys.stdout.buffer,
        redactor=redactor,
        server_framing=Framing(args.server_framing),
        name=args.name,
    )
    signal.signal(signal.SIGTERM, _terminate)
    proxy.run()
    return 0


def _load_cassette(path: str) -> Cassette:
    try:
        return Cassette.load(path)
    except CassetteError as exc:
        raise SystemExit(f"mcp-vcr: {exc}") from exc


def _engine(args: argparse.Namespace) -> ReplayEngine:
    matcher = Matcher.create(args.match, args.ignore)
    return ReplayEngine(
        _load_cassette(args.cassette), matcher, args.mode, allow_repeats=not args.no_repeats
    )


def cmd_replay(args: argparse.Namespace) -> int:
    server = ReplayServer(_engine(args), realtime=args.realtime)
    stats = server.serve(sys.stdin.buffer, sys.stdout.buffer)
    if stats.misses and args.strict:
        return 1
    return 0


def _add_replay_options(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--match",
        choices=[s.value for s in Strategy],
        default=Strategy.CANONICAL.value,
        help="request matching strategy (default: canonical)",
    )
    p.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="PATH",
        help="fuzzy: dotted path (params.arguments.ts, * wildcard) or bare key to ignore",
    )
    p.add_argument(
        "--mode", choices=[m.value for m in ReplayMode], default=ReplayMode.ORDERED.value
    )
    p.add_argument("--no-repeats", action="store_true", help="never re-serve a used interaction")
    p.add_argument("--realtime", action="store_true", help="reproduce recorded latencies")


def _chaos_profile(args: argparse.Namespace) -> ChaosProfile:
    try:
        profile = ChaosProfile.load(args.profile) if args.profile else ChaosProfile()
        return profile.apply_flags(
            seed=args.seed,
            latency=args.latency,
            errors=args.error,
            timeout_rate=args.timeout_rate,
            timeout_ms=args.timeout_ms,
            corrupt_rate=args.corrupt_rate,
            corrupt_kinds=args.corrupt_kinds.split(",") if args.corrupt_kinds else None,
            rate_limit_after=args.rate_limit_after,
            rate_limit_burst=args.rate_limit_burst,
        )
    except (ChaosConfigError, OSError) as exc:
        raise SystemExit(f"mcp-vcr: {exc}") from exc


def cmd_chaos(args: argparse.Namespace, command: list[str]) -> int:
    from .recorder import RecordProxy

    engine = ChaosEngine(_chaos_profile(args))
    signal.signal(signal.SIGTERM, _terminate)
    try:
        if args.cassette:
            ReplayServer(_engine(args), realtime=args.realtime, chaos=engine).serve(
                sys.stdin.buffer, sys.stdout.buffer
            )
        elif command:
            RecordProxy(
                command,
                args.output,
                client_in=sys.stdin.buffer,
                client_out=sys.stdout.buffer,
                chaos=engine,
            ).run()
        else:
            print("mcp-vcr chaos: give --cassette or a server command after --", file=sys.stderr)
            return 2
    finally:
        if args.report:
            engine.report.save(args.report)
    return 0


def _write(path: str | None, text: str) -> None:
    if path is None or path == "-":
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text, encoding="utf-8")


def cmd_diff(args: argparse.Namespace) -> int:
    from .diff import diff_cassettes
    from .report import render_markdown, render_terminal

    diff = diff_cassettes(_load_cassette(args.baseline), _load_cassette(args.candidate))
    if args.format == "json":
        text = json.dumps(diff.to_dict(), indent=2)
    elif args.format == "markdown":
        text = render_markdown(diff)
    else:
        text = render_terminal(diff, color=args.output is None and sys.stdout.isatty())
    _write(args.output, text)
    return 1 if args.exit_code and diff.breaking_changes else 0


def cmd_gate(args: argparse.Namespace) -> int:
    from .diff import diff_cassettes
    from .gate import GateConfig, GateConfigError, evaluate
    from .report import render_html, render_junit, render_markdown, render_terminal

    try:
        config = GateConfig.load(args.config) if args.config else GateConfig()
    except (GateConfigError, OSError) as exc:
        raise SystemExit(f"mcp-vcr: {exc}") from exc
    config.override(
        max_p95_regression_pct=args.max_p95_regression_pct,
        max_p50_regression_pct=args.max_p50_regression_pct,
        max_payload_growth_pct=args.max_payload_growth_pct,
        min_latency_ms_for_regression=args.min_latency_ms,
    )
    if args.allow_breaking:
        config.fail_on_breaking_schema = False
    if args.allow_new_errors:
        config.fail_on_new_errors = False
    if args.fail_on_shape_drift:
        config.fail_on_shape_drift = True
    baseline, candidate = _load_cassette(args.baseline), _load_cassette(args.candidate)
    diff = diff_cassettes(baseline, candidate)
    result = evaluate(diff, config)
    print(render_terminal(diff, result, color=sys.stdout.isatty()))
    if args.markdown:
        _write(args.markdown, render_markdown(diff, result))
    if args.junit:
        _write(args.junit, render_junit(result))
    if args.json:
        _write(args.json, json.dumps({"diff": diff.to_dict(), "gate": result.to_dict()}, indent=2))
    if args.html:
        _write(args.html, render_html(candidate, diff, result))
    return result.exit_code


def cmd_report(args: argparse.Namespace) -> int:
    from .diff import diff_cassettes
    from .gate import evaluate
    from .report import render_cassette_summary, render_html

    cassette = _load_cassette(args.cassette)
    diff = gate = None
    if args.baseline:
        diff = diff_cassettes(_load_cassette(args.baseline), cassette)
        gate = evaluate(diff)
    chaos = None
    if args.chaos_report:
        try:
            chaos = json.loads(Path(args.chaos_report).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"mcp-vcr: cannot read chaos report: {exc}") from exc
    _write(args.output, render_html(cassette, diff, gate, chaos))
    print(render_cassette_summary(cassette))
    print(f"report written to {args.output}")
    return 0


def cmd_exercise(args: argparse.Namespace, command: list[str]) -> int:
    from .client import StdioClient, run_workload

    if not command:
        print("mcp-vcr exercise: missing server command after --", file=sys.stderr)
        return 2
    with StdioClient(command, Framing(args.framing), timeout=args.timeout) as client:
        result = run_workload(client, rounds=args.rounds)
    print(json.dumps(result.to_dict(), indent=2))
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    from .report import render_cassette_summary

    print(render_cassette_summary(_load_cassette(args.cassette)))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp-vcr",
        description="Record, replay, break, and diff Model Context Protocol servers.",
    )
    parser.add_argument("--version", action="version", version=f"mcp-vcr {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    rec = sub.add_parser("record", help="proxy a stdio MCP server and record a cassette")
    rec.add_argument("-o", "--output", required=True, help="cassette path (.yaml or .json)")
    rec.add_argument("--name", help="cassette name (defaults to the file stem)")
    rec.add_argument("--redact-key", action="append", default=[], metavar="KEY")
    rec.add_argument("--redact-pattern", action="append", default=[], metavar="REGEX")
    rec.add_argument("--no-redact", action="store_true", help="disable redaction (not recommended)")
    rec.add_argument(
        "--server-framing", choices=[f.value for f in Framing], default=Framing.AUTO.value
    )

    rep = sub.add_parser("replay", help="serve a cassette as an offline stdio MCP server")
    rep.add_argument("cassette")
    _add_replay_options(rep)
    rep.add_argument("--strict", action="store_true", help="exit 1 if any request was unmatched")

    chaos = sub.add_parser(
        "chaos", help="inject seeded faults into a replayed cassette or a live server"
    )
    chaos.add_argument("--cassette", help="replay this cassette (otherwise proxy a live server)")
    chaos.add_argument("--profile", help="chaos profile (.yaml or .json)")
    chaos.add_argument("--report", help="write the chaos report here (.json or .yaml)")
    chaos.add_argument("-o", "--output", help="live mode: also record a cassette")
    chaos.add_argument("--seed", type=int)
    chaos.add_argument("--latency", help="fixed:MS | uniform:MIN:MAX | lognormal:MEDIAN[:SIGMA]")
    chaos.add_argument("--error", action="append", default=[], metavar="CODE:RATE[:TOOL]")
    chaos.add_argument("--timeout-rate", type=float)
    chaos.add_argument("--timeout-ms", type=float)
    chaos.add_argument("--corrupt-rate", type=float)
    chaos.add_argument("--corrupt-kinds", help="comma list of truncate,drop_field,wrong_type")
    chaos.add_argument("--rate-limit-after", type=int, metavar="N")
    chaos.add_argument("--rate-limit-burst", type=int, metavar="N")
    _add_replay_options(chaos)

    dif = sub.add_parser("diff", help="compare two cassettes (schema, shape, errors, latency)")
    dif.add_argument("baseline")
    dif.add_argument("candidate")
    dif.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    dif.add_argument("-o", "--output", help="write to a file instead of stdout")
    dif.add_argument("--exit-code", action="store_true", help="exit 1 on breaking schema changes")

    gate = sub.add_parser("gate", help="CI regression gate: exit 1 when thresholds are violated")
    gate.add_argument("baseline")
    gate.add_argument("candidate")
    gate.add_argument("--config", help="gate config (.yaml/.json, optionally under a 'gate' key)")
    gate.add_argument("--max-p95-regression-pct", type=float)
    gate.add_argument("--max-p50-regression-pct", type=float)
    gate.add_argument("--max-payload-growth-pct", type=float)
    gate.add_argument("--min-latency-ms", type=float, help="ignore regressions below this latency")
    gate.add_argument("--allow-breaking", action="store_true")
    gate.add_argument("--allow-new-errors", action="store_true")
    gate.add_argument("--fail-on-shape-drift", action="store_true")
    gate.add_argument("--markdown", metavar="PATH", help="write a PR-comment Markdown summary")
    gate.add_argument("--junit", metavar="PATH", help="write JUnit XML")
    gate.add_argument("--json", metavar="PATH", help="write diff and gate results as JSON")
    gate.add_argument("--html", metavar="PATH", help="write the HTML report")

    rep_html = sub.add_parser("report", help="render a self-contained HTML trace report")
    rep_html.add_argument("cassette")
    rep_html.add_argument("-o", "--output", default="mcp-vcr-report.html")
    rep_html.add_argument("--baseline", help="include a diff and gate against this cassette")
    rep_html.add_argument("--chaos-report", help="overlay faults from a chaos report (.json)")

    info = sub.add_parser("info", help="print a cassette summary")
    info.add_argument("cassette")

    exe = sub.add_parser("exercise", help="drive a server with a scripted demo agent workload")
    exe.add_argument("--rounds", type=int, default=1)
    exe.add_argument("--timeout", type=float, default=15.0)
    exe.add_argument("--framing", choices=["ndjson", "content-length"], default="ndjson")

    demo = sub.add_parser("demo-server", help="run the bundled demo MCP server")
    demo.add_argument("--variant", choices=["v1", "v2"], default="v1")
    demo.add_argument("--latency-ms", type=float, default=0.0)
    demo.add_argument("--seed", type=int, default=7)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    own, command = _split_command(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(own)
    if args.command == "record":
        return cmd_record(args, command)
    if args.command == "replay":
        return cmd_replay(args)
    if args.command == "chaos":
        return cmd_chaos(args, command)
    handlers = {
        "diff": cmd_diff,
        "gate": cmd_gate,
        "report": cmd_report,
        "info": cmd_info,
    }
    if args.command in handlers:
        return handlers[args.command](args)
    if args.command == "exercise":
        return cmd_exercise(args, command)
    if args.command == "demo-server":
        from . import demo_server

        return demo_server.main(
            [
                "--variant",
                args.variant,
                "--latency-ms",
                str(args.latency_ms),
                "--seed",
                str(args.seed),
            ]
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
