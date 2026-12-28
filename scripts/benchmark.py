"""Benchmark live vs. proxied vs. replayed MCP sessions and render the README figures.

Usage:  python scripts/benchmark.py [--sessions 5] [--rounds 3] [--latency-ms 40]

Writes docs/assets/latency_and_replay_benchmark.png, docs/assets/trace_timeline_preview.png
and docs/assets/benchmark_results.json. Requires matplotlib (pip install -e ".[figures]").
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Patch

from mcp_vcr.cassette import Cassette
from mcp_vcr.client import StdioClient, run_workload
from mcp_vcr.stats import percentile

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs" / "assets"
VCR = [sys.executable, "-m", "mcp_vcr.cli"]
PROFILE = ROOT / "examples" / "chaos-profile.yaml"

COLORS = {
    "live": "#4C72B0",
    "record proxy": "#55A868",
    "replay": "#DD8452",
    "replay + chaos": "#8172B3",
}


def session(command: list[str], rounds: int) -> tuple[list[float], float, dict[str, object]]:
    with StdioClient(command, timeout=30) as client:
        result = run_workload(client, rounds=rounds)
    return result.latencies_ms, result.wall_ms, result.to_dict()


def benchmark(sessions: int, rounds: int, latency_ms: float, workdir: Path) -> dict[str, object]:
    demo = [*VCR, "demo-server", "--latency-ms", str(latency_ms)]
    cassette = workdir / "baseline.yaml"
    modes: dict[str, list[str]] = {
        "live": demo,
        "record proxy": [*VCR, "record", "-o", str(cassette), "--", *demo],
        "replay": [*VCR, "replay", str(cassette)],
        "replay + chaos": [
            *VCR,
            "chaos",
            "--cassette",
            str(cassette),
            "--profile",
            str(PROFILE),
            "--report",
            str(workdir / "chaos.json"),
        ],
    }
    results: dict[str, object] = {}
    for name, command in modes.items():
        lat: list[float] = []
        walls: list[float] = []
        last: dict[str, object] = {}
        for _ in range(sessions):
            per_call, wall, last = session(command, rounds)
            lat.extend(per_call)
            walls.append(wall)
        results[name] = {
            "latencies_ms": [round(x, 3) for x in lat],
            "session_wall_ms": [round(x, 2) for x in walls],
            "p50_ms": round(percentile(lat, 50), 3),
            "p95_ms": round(percentile(lat, 95), 3),
            "median_session_ms": round(statistics.median(walls), 2),
            "last_session": last,
        }
        print(
            f"{name:<15} p50 {percentile(lat, 50):8.2f} ms  p95 {percentile(lat, 95):8.2f} ms  "
            f"session {statistics.median(walls):8.1f} ms  {last}"
        )
    return results


def figure_benchmark(
    results: dict[str, dict[str, object]], meta: dict[str, object], out: Path
) -> None:
    plt.rcParams.update({"font.size": 10, "axes.spines.top": False, "axes.spines.right": False})
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4.6), gridspec_kw={"width_ratios": [1.35, 1]})
    names = list(results)
    data = [results[n]["latencies_ms"] for n in names]
    parts = ax1.violinplot(data, showmedians=False, showextrema=False, widths=0.8)
    for body, name in zip(parts["bodies"], names, strict=True):  # type: ignore[arg-type]
        body.set_facecolor(COLORS[name])
        body.set_alpha(0.35)
    ax1.boxplot(data, widths=0.18, showfliers=False, medianprops={"color": "black"})
    ax1.set_yscale("log")
    ax1.set_xticks(range(1, len(names) + 1), names)
    ax1.set_ylabel("per-call latency seen by the client (ms, log)")
    ax1.set_title("Per-call latency", loc="left", fontweight="bold")
    for i, n in enumerate(names, start=1):
        r = results[n]
        ax1.annotate(
            f"p50 {r['p50_ms']:.2f}\np95 {r['p95_ms']:.2f}",
            (i, r["p95_ms"]),
            xytext=(18, 6),
            textcoords="offset points",
            fontsize=8,
            color="#333",
        )

    walls = [results[n]["median_session_ms"] for n in names]
    bars = ax2.barh(names[::-1], walls[::-1], color=[COLORS[n] for n in names[::-1]])
    live = float(results["live"]["median_session_ms"])  # type: ignore[arg-type]
    for bar, value in zip(bars, walls[::-1], strict=True):
        speed = live / float(value)  # type: ignore[arg-type]
        label = f"{value:,.0f} ms" + (f"\n{speed:,.1f}x faster" if speed > 1.5 else "")
        ax2.text(
            bar.get_width() * 1.15,
            bar.get_y() + bar.get_height() / 2,
            label,
            va="center",
            fontsize=9,
        )
    ax2.set_xscale("log")
    ax2.set_xlim(right=max(walls) * 6)  # type: ignore[type-var,operator]
    ax2.set_xlabel("median wall time per agent session (ms, log)")
    ax2.set_title(
        f"Session time ({meta['calls_per_session']} MCP calls)", loc="left", fontweight="bold"
    )
    fig.suptitle(
        f"mcp-vcr benchmark: demo MCP server with ~{meta['latency_ms']:.0f} ms simulated tool latency, "
        f"{meta['sessions']} sessions per mode",
        x=0.01,
        ha="left",
        fontsize=11,
    )
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)


def _offsets(cassette: Cassette) -> list[float]:
    stamps = [datetime.fromisoformat(i.timestamp).timestamp() * 1000 for i in cassette.interactions]
    return [s - stamps[0] for s in stamps]


def figure_timeline(baseline: Cassette, candidate: Cassette, breaking: int, out: Path) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(12, 5.2), sharey=True)
    for ax, cassette, title in (
        (axes[0], baseline, "baseline: demo-tracker v1"),
        (axes[1], candidate, f"candidate: demo-tracker v2  ({breaking} breaking schema changes)"),
    ):
        labels = [f"#{i.index} {i.endpoint}" for i in cassette.interactions]
        for row, (item, start) in enumerate(
            zip(cassette.interactions, _offsets(cassette), strict=True)
        ):
            color = "#C44E52" if item.error else "#4C72B0"
            width = max(item.latency_ms, 2.5)
            ax.barh(row, width, left=start, color=color, height=0.62)
            label = (
                f"{item.latency_ms:.1f} ms" if item.latency_ms < 10 else f"{item.latency_ms:.0f} ms"
            )
            if item.error:
                err = (item.response or {}).get("error")
                label += f"  error {err['code']}" if isinstance(err, dict) else "  isError"
            ax.text(start + width + 4, row, label, va="center", fontsize=7.5)
        ax.set_yticks(range(len(labels)), labels, fontsize=8)
        ax.invert_yaxis()
        ax.set_xlabel("time since session start (ms)")
        ax.set_title(title, loc="left", fontweight="bold", fontsize=10)
        ax.grid(axis="x", alpha=0.25)
        ax.spines[["top", "right"]].set_visible(False)
    axes[1].legend(
        handles=[Patch(color="#4C72B0", label="ok"), Patch(color="#C44E52", label="error")],
        loc="lower right",
        frameon=False,
    )
    fig.suptitle(
        "Recorded trace timelines (the same view the HTML report renders)", x=0.01, ha="left"
    )
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sessions", type=int, default=5)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--latency-ms", type=float, default=40.0)
    args = parser.parse_args()
    ASSETS.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        results = benchmark(args.sessions, args.rounds, args.latency_ms, work)
        # Trace timelines: one v1 and one v2 session recorded with the same workload.
        for variant in ("v1", "v2"):
            cmd = [
                *VCR,
                "record",
                "-o",
                str(work / f"{variant}.yaml"),
                "--",
                *VCR,
                "demo-server",
                "--variant",
                variant,
                "--latency-ms",
                str(args.latency_ms),
            ]
            session(cmd, 1)
        from mcp_vcr.diff import diff_cassettes

        v1, v2 = Cassette.load(work / "v1.yaml"), Cassette.load(work / "v2.yaml")
        diff = diff_cassettes(v1, v2)
        figure_timeline(v1, v2, len(diff.breaking_changes), ASSETS / "trace_timeline_preview.png")
    meta = {
        "sessions": args.sessions,
        "rounds": args.rounds,
        "calls_per_session": 1 + 12 * args.rounds,
        "latency_ms": args.latency_ms,
        "python": platform.python_version(),
        "platform": platform.platform(terse=True),
    }
    figure_benchmark(results, meta, ASSETS / "latency_and_replay_benchmark.png")  # type: ignore[arg-type]
    summary = {
        k: {kk: vv for kk, vv in v.items() if kk != "latencies_ms"} for k, v in results.items()
    }  # type: ignore[attr-defined]
    (ASSETS / "benchmark_results.json").write_text(
        json.dumps({"meta": meta, "results": summary}, indent=2) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
