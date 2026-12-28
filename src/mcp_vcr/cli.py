"""Command line interface for mcp-vcr."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Sequence
from types import FrameType

from . import __version__
from .redaction import Redactor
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
