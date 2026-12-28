"""Command line interface for mcp-vcr."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Sequence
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
        i = args.index("--")
        return args[:i], args[i + 1 :]
    return args, []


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
    chaos.add_argument("--rate-limit-after", type=int, metavar="N")
    chaos.add_argument("--rate-limit-burst", type=int, metavar="N")
    _add_replay_options(chaos)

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
