"""Report renderers: terminal, Markdown, JUnit XML and a self-contained HTML timeline."""

from __future__ import annotations

import html
import json
from datetime import datetime
from typing import Any
from xml.etree import ElementTree as ET

from . import __version__
from .cassette import Cassette
from .diff import DiffResult
from .gate import GateResult
from .protocol import JsonObject

# -- terminal ---------------------------------------------------------------------------

_COLORS = {"red": "31", "green": "32", "yellow": "33", "dim": "2", "bold": "1"}


def _c(text: str, color: str, enabled: bool) -> str:
    return f"\033[{_COLORS[color]}m{text}\033[0m" if enabled else text


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    if value == float("inf"):
        return "new"
    return f"{value:+.1f}%"


def render_cassette_summary(cassette: Cassette) -> str:
    s = cassette.summary()
    lines = [
        f"cassette  {cassette.metadata.get('name', '?')}  ({s['interactions']} interactions, "
        f"{s['tools']} tools, {s['errors']} errors)",
        f"latency   p50 {s['p50_ms']:.2f} ms   p95 {s['p95_ms']:.2f} ms   total {s['total_ms']:.1f} ms",
        f"payload   mean response {s['mean_response_bytes']:.0f} B",
    ]
    for endpoint, items in sorted(cassette.by_endpoint().items()):
        errs = sum(1 for i in items if i.error)
        lines.append(f"  {endpoint:<40} x{len(items):<3} errors {errs}")
    return "\n".join(lines)


def render_terminal(diff: DiffResult, gate: GateResult | None = None, color: bool = False) -> str:
    out: list[str] = [
        _c(f"mcp-vcr diff: {diff.baseline_name} -> {diff.candidate_name}", "bold", color),
        "",
    ]
    if diff.schema_changes:
        out.append(_c("Schema changes", "bold", color))
        for ch in diff.schema_changes:
            tag = _c("BREAKING", "red", color) if ch.breaking else _c("ok", "green", color)
            out.append(f"  [{tag}] {ch.tool}: {ch.detail}")
    else:
        out.append("Schema changes: none")
    if diff.new_errors:
        out.append(_c("New errors", "bold", color))
        out.extend(f"  {e.endpoint} x{e.count}: {e.message}" for e in diff.new_errors)
    if diff.shape_drift:
        out.append(_c("Response shape drift", "bold", color))
        for s in diff.shape_drift:
            out.append(f"  {s.endpoint}")
            lines = s.lines()
            out.extend(_c(f"    {line}", "dim", color) for line in lines[:8])
            if len(lines) > 8:
                out.append(_c(f"    ... and {len(lines) - 8} more", "dim", color))
    out.append("")
    out.append(
        f"latency p50 {diff.p50_ms.baseline:.2f} -> {diff.p50_ms.candidate:.2f} ms "
        f"({_fmt_pct(diff.p50_ms.change_pct)}), p95 {diff.p95_ms.baseline:.2f} -> "
        f"{diff.p95_ms.candidate:.2f} ms ({_fmt_pct(diff.p95_ms.change_pct)})"
    )
    agg = diff.mean_response_bytes
    out.append(
        f"payload mean {agg.baseline:.0f} -> {agg.candidate:.0f} B ({_fmt_pct(agg.change_pct)})"
    )
    out.extend(_c(f"note: {n}", "dim", color) for n in diff.notes)
    if gate is not None:
        out.append("")
        verdict = _c("PASSED", "green", color) if gate.passed else _c("FAILED", "red", color)
        out.append(_c("Gate ", "bold", color) + verdict)
        for check in gate.checks:
            mark = "skip" if check.skipped else ("pass" if check.passed else "FAIL")
            colour = "dim" if check.skipped else ("green" if check.passed else "red")
            out.append(f"  {_c(f'{mark:<4}', colour, color)} {check.name:<24} {check.detail}")
    return "\n".join(out)


# -- markdown -------------------------------------------------------------------------


def _md(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_markdown(diff: DiffResult, gate: GateResult | None = None) -> str:
    lines: list[str] = []
    if gate is not None:
        icon = "✅ passed" if gate.passed else "❌ failed"
        lines += [f"## mcp-vcr contract gate: {icon}", ""]
        lines += ["| Check | Result | Detail |", "|---|---|---|"]
        for c in gate.checks:
            res = "⏭️ skipped" if c.skipped else ("✅" if c.passed else "❌")
            lines.append(f"| `{c.name}` | {res} | {_md(c.detail)} |")
        lines.append("")
    else:
        lines += [f"## mcp-vcr diff: `{diff.baseline_name}` → `{diff.candidate_name}`", ""]
    lines += [
        "| Metric | Baseline | Candidate | Change |",
        "|---|---:|---:|---:|",
        f"| p50 latency | {diff.p50_ms.baseline:.2f} ms | {diff.p50_ms.candidate:.2f} ms | {_fmt_pct(diff.p50_ms.change_pct)} |",
        f"| p95 latency | {diff.p95_ms.baseline:.2f} ms | {diff.p95_ms.candidate:.2f} ms | {_fmt_pct(diff.p95_ms.change_pct)} |",
        f"| mean response | {diff.mean_response_bytes.baseline:.0f} B | {diff.mean_response_bytes.candidate:.0f} B | {_fmt_pct(diff.mean_response_bytes.change_pct)} |",
        "",
    ]
    if diff.schema_changes:
        lines += ["### Schema changes", "", "| Tool | Change | Breaking |", "|---|---|:---:|"]
        lines += [
            f"| `{_md(c.tool)}` | {_md(c.detail)} | {'⚠️ yes' if c.breaking else 'no'} |"
            for c in diff.schema_changes
        ]
        lines.append("")
    if diff.new_errors:
        lines += ["### New errors", "", "| Endpoint | Count | First error |", "|---|---:|---|"]
        lines += [
            f"| `{_md(e.endpoint)}` | {e.count} | {_md(e.message)} |" for e in diff.new_errors
        ]
        lines.append("")
    if diff.shape_drift:
        lines += ["### Response shape drift", ""]
        for s in diff.shape_drift:
            lines += [
                f"<details><summary><code>{html.escape(s.endpoint)}</code></summary>",
                "",
                "```diff",
                *s.lines(),
                "```",
                "</details>",
                "",
            ]
    rows = [e for e in diff.endpoints if e.baseline and e.candidate]
    if rows:
        lines += [
            "<details><summary>Per-endpoint latency and payload</summary>",
            "",
            "| Endpoint | p95 base | p95 cand | Δ p95 | Δ bytes |",
            "|---|---:|---:|---:|---:|",
        ]
        for e in rows:
            assert e.baseline is not None and e.candidate is not None
            lines.append(
                f"| `{_md(e.endpoint)}` | {e.baseline.p95_ms:.2f} | {e.candidate.p95_ms:.2f} | "
                f"{_fmt_pct(e.p95_change_pct)} | {_fmt_pct(e.bytes_change_pct)} |"
            )
        lines += ["", "</details>", ""]
    lines.append(f"<sub>Generated by mcp-vcr {__version__}</sub>")
    return "\n".join(lines) + "\n"


# -- junit ----------------------------------------------------------------------------


def render_junit(gate: GateResult, name: str = "mcp-vcr gate") -> str:
    suite = ET.Element(
        "testsuite",
        name=name,
        tests=str(len(gate.checks)),
        failures=str(len(gate.failures)),
        skipped=str(sum(1 for c in gate.checks if c.skipped)),
        errors="0",
    )
    for check in gate.checks:
        case = ET.SubElement(suite, "testcase", classname="mcp_vcr.gate", name=check.name)
        if check.skipped:
            ET.SubElement(case, "skipped", message=check.detail)
        elif not check.passed:
            failure = ET.SubElement(case, "failure", message=check.detail, type="GateFailure")
            failure.text = check.detail
        else:
            out = ET.SubElement(case, "system-out")
            out.text = check.detail
    suites = ET.Element("testsuites")
    suites.append(suite)
    ET.indent(suites)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(suites, encoding="unicode") + "\n"
    )


# -- html -----------------------------------------------------------------------------


def _offsets(cassette: Cassette) -> list[float]:
    stamps: list[float | None] = []
    for i in cassette.interactions:
        try:
            stamps.append(datetime.fromisoformat(i.timestamp).timestamp() * 1000.0)
        except ValueError:
            stamps.append(None)
    if any(s is None for s in stamps):
        # Fall back to a sequential layout when timestamps are missing.
        out, t = [], 0.0
        for i in cassette.interactions:
            out.append(t)
            t += i.latency_ms
        return out
    first = min(s for s in stamps if s is not None)
    return [round((s or first) - first, 3) for s in stamps]


def _chaos_by_index(cassette: Cassette, chaos: JsonObject | None) -> dict[int, list[str]]:
    """Map chaos call numbers back to interaction indices (replay order)."""
    if not chaos:
        return {}
    excluded = set((chaos.get("profile") or {}).get("exclude_methods") or [])
    eligible = [i.index for i in cassette.interactions if i.method not in excluded]
    out: dict[int, list[str]] = {}
    for event in chaos.get("events") or []:
        call = int(event.get("call", 0))
        if 1 <= call <= len(eligible):
            out.setdefault(eligible[call - 1], []).append(f"{event['fault']} ({event['detail']})")
    return out


def build_report_data(
    cassette: Cassette,
    diff: DiffResult | None = None,
    gate: GateResult | None = None,
    chaos: JsonObject | None = None,
) -> JsonObject:
    offsets = _offsets(cassette)
    faults = _chaos_by_index(cassette, chaos)
    return {
        "name": cassette.metadata.get("name", "cassette"),
        "metadata": cassette.metadata,
        "summary": cassette.summary(),
        "interactions": [
            {
                "index": i.index,
                "endpoint": i.endpoint,
                "method": i.method,
                "start": offsets[n],
                "latency": i.latency_ms,
                "error": i.error,
                "answered": i.response is not None,
                "req_bytes": i.request_bytes,
                "res_bytes": i.response_bytes,
                "faults": faults.get(i.index, []),
                "request": i.request,
                "response": i.response,
            }
            for n, i in enumerate(cassette.interactions)
        ],
        "diff": diff.to_dict() if diff else None,
        "gate": gate.to_dict() if gate else None,
        "chaos": {
            "counts": chaos.get("counts"),
            "calls": chaos.get("calls"),
            "events": chaos.get("events"),
        }
        if chaos
        else None,
        "version": __version__,
    }


def render_html(
    cassette: Cassette,
    diff: DiffResult | None = None,
    gate: GateResult | None = None,
    chaos: JsonObject | None = None,
) -> str:
    data = build_report_data(cassette, diff, gate, chaos)
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    title = html.escape(f"mcp-vcr report: {data['name']}")
    return _HTML.replace("__TITLE__", title).replace("__DATA__", payload)


_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--line:#30363d;--fg:#e6edf3;--mute:#8b949e;--ok:#3fb950;--err:#f85149;
--warn:#d29922;--acc:#58a6ff;--chaos:#bc8cff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
header{padding:20px 28px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:14px}
header h1{font-size:18px;margin:0}header .tag{color:var(--mute);font-size:12px}
.badge{padding:3px 10px;border-radius:999px;font-weight:600;font-size:12px}
.pass{background:#12361f;color:var(--ok)}.fail{background:#3d1214;color:var(--err)}
main{padding:20px 28px;display:grid;gap:20px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.card b{display:block;font-size:20px}.card span{color:var(--mute);font-size:12px;text-transform:uppercase}
section{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px}
section h2{font-size:15px;margin:0 0 12px}
.row{display:grid;grid-template-columns:44px 230px 1fr 80px;align-items:center;gap:8px;padding:3px 4px;
border-radius:6px;cursor:pointer}.row:hover,.row.sel{background:#1f2630}
.idx{color:var(--mute);font-variant-numeric:tabular-nums}.ep{white-space:nowrap;overflow:hidden;
text-overflow:ellipsis;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
.track{position:relative;height:14px;background:#0b0f14;border-radius:4px}
.bar{position:absolute;top:2px;height:10px;border-radius:3px;background:var(--acc);min-width:3px}
.bar.err{background:var(--err)}.bar.miss{background:var(--warn)}
.flt{position:absolute;top:-2px;width:4px;height:18px;background:var(--chaos);border-radius:2px}
.ms{text-align:right;color:var(--mute);font-variant-numeric:tabular-nums;font-size:12px}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:6px 8px;
border-bottom:1px solid var(--line)}th{color:var(--mute);font-weight:500}td.n{text-align:right;
font-variant-numeric:tabular-nums}.brk{color:var(--err);font-weight:600}.okc{color:var(--ok)}
pre{background:#0b0f14;border:1px solid var(--line);border-radius:8px;padding:12px;overflow:auto;
max-height:420px;font-size:12px;margin:0}.insp{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.legend{display:flex;gap:16px;color:var(--mute);font-size:12px;margin-bottom:8px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:middle}
footer{color:var(--mute);font-size:12px;padding:0 28px 24px}
@media(max-width:800px){.row{grid-template-columns:34px 1fr 60px}.track{grid-column:1/-1}.insp{grid-template-columns:1fr}}
</style>
</head>
<body>
<header><h1 id="title"></h1><span class="tag" id="meta"></span><span id="verdict"></span></header>
<main>
<div class="cards" id="cards"></div>
<section><h2>Trace timeline</h2>
<div class="legend"><span><i style="background:var(--acc)"></i>ok</span><span><i style="background:var(--err)"></i>error</span>
<span><i style="background:var(--warn)"></i>no response</span><span><i style="background:var(--chaos)"></i>chaos fault</span></div>
<div id="timeline"></div></section>
<section><h2 id="insp-title">Inspector: click a row</h2><div class="insp"><div><h2>Request</h2><pre id="req">-</pre></div>
<div><h2>Response</h2><pre id="res">-</pre></div></div><div id="faults"></div></section>
<section><h2>Endpoints</h2><table id="endpoints"></table></section>
<div id="diff"></div>
<div id="chaos"></div>
</main>
<footer id="foot"></footer>
<script id="data" type="application/json">__DATA__</script>
<script>
const D=JSON.parse(document.getElementById("data").textContent);
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmt=(n,d=2)=>Number(n).toFixed(d);
$("title").textContent="mcp-vcr · "+D.name;
const si=D.metadata.server_info||{};
$("meta").textContent=[si.name&&(si.name+" "+(si.version||"")),D.metadata.protocol_version,D.metadata.recorded_at].filter(Boolean).join(" · ");
if(D.gate){$("verdict").innerHTML='<span class="badge '+(D.gate.passed?"pass":"fail")+'">gate '+(D.gate.passed?"passed":"failed")+"</span>";}
const S=D.summary;
const cards=[["interactions",S.interactions],["tools",S.tools],["errors",S.errors],["p50",fmt(S.p50_ms)+" ms"],
["p95",fmt(S.p95_ms)+" ms"],["total",fmt(S.total_ms,1)+" ms"],["mean resp",Math.round(S.mean_response_bytes)+" B"]];
if(D.chaos)cards.push(["chaos faults",Object.entries(D.chaos.counts||{}).filter(([k])=>k!=="latency").reduce((a,[,v])=>a+v,0)]);
$("cards").innerHTML=cards.map(([k,v])=>'<div class="card"><span>'+k+"</span><b>"+esc(v)+"</b></div>").join("");
const I=D.interactions;const span=Math.max(1,...I.map(i=>i.start+i.latency));
$("timeline").innerHTML=I.map((i,n)=>{const l=i.start/span*100,w=Math.max(.4,i.latency/span*100);
const cls=!i.answered?"miss":i.error?"err":"";const f=i.faults.length?'<span class="flt" style="left:'+l+'%" title="'+esc(i.faults.join(", "))+'"></span>':"";
return '<div class="row" data-n="'+n+'"><span class="idx">#'+i.index+'</span><span class="ep" title="'+esc(i.endpoint)+'">'+esc(i.endpoint)+
'</span><div class="track"><span class="bar '+cls+'" style="left:'+l+"%;width:"+w+'%"></span>'+f+'</div><span class="ms">'+fmt(i.latency)+" ms</span></div>";}).join("");
document.querySelectorAll(".row").forEach(r=>r.addEventListener("click",()=>{document.querySelectorAll(".row.sel").forEach(x=>x.classList.remove("sel"));
r.classList.add("sel");const i=I[+r.dataset.n];$("insp-title").textContent="Inspector: #"+i.index+" "+i.endpoint+" · "+fmt(i.latency)+" ms · "+i.req_bytes+" B → "+i.res_bytes+" B";
$("req").textContent=JSON.stringify(i.request,null,2);$("res").textContent=i.response?JSON.stringify(i.response,null,2):"(no response recorded)";
$("faults").innerHTML=i.faults.length?"<p>Chaos: "+i.faults.map(esc).join(", ")+"</p>":"";}));
const groups={};I.forEach(i=>{(groups[i.endpoint]=groups[i.endpoint]||[]).push(i)});
const pct=(a,p)=>{if(!a.length)return 0;const s=[...a].sort((x,y)=>x-y),r=(s.length-1)*p/100,lo=Math.floor(r),hi=Math.min(lo+1,s.length-1);return s[lo]+(s[hi]-s[lo])*(r-lo)};
$("endpoints").innerHTML="<tr><th>Endpoint</th><th>Calls</th><th>Errors</th><th>p50 ms</th><th>p95 ms</th><th>Mean resp B</th></tr>"+
Object.keys(groups).sort().map(k=>{const g=groups[k],lat=g.filter(i=>i.answered).map(i=>i.latency);return "<tr><td class=ep>"+esc(k)+'</td><td class="n">'+g.length+
'</td><td class="n">'+g.filter(i=>i.error).length+'</td><td class="n">'+fmt(pct(lat,50))+'</td><td class="n">'+fmt(pct(lat,95))+
'</td><td class="n">'+Math.round(g.reduce((a,i)=>a+i.res_bytes,0)/g.length)+"</td></tr>"}).join("");
if(D.diff){const d=D.diff;let h="<section><h2>Contract diff: "+esc(d.baseline)+" → "+esc(d.candidate)+"</h2>";
if(D.gate){h+="<table><tr><th>Gate check</th><th>Result</th><th>Detail</th></tr>"+D.gate.checks.map(c=>"<tr><td>"+esc(c.name)+"</td><td class="+(c.skipped?"":c.passed?"okc":"brk")+">"+(c.skipped?"skipped":c.passed?"pass":"FAIL")+"</td><td>"+esc(c.detail)+"</td></tr>").join("")+"</table><br>";}
h+="<table><tr><th>Tool</th><th>Change</th><th>Breaking</th></tr>"+(d.schema_changes.length?d.schema_changes.map(c=>"<tr><td class=ep>"+esc(c.tool)+"</td><td>"+esc(c.detail)+"</td><td class="+(c.breaking?"brk":"okc")+">"+(c.breaking?"yes":"no")+"</td></tr>").join(""):"<tr><td colspan=3>No schema changes</td></tr>")+"</table>";
if(d.new_errors.length)h+="<br><table><tr><th>New error endpoint</th><th>Count</th><th>Message</th></tr>"+d.new_errors.map(e=>"<tr><td class=ep>"+esc(e.endpoint)+'</td><td class="n">'+e.count+"</td><td>"+esc(e.message)+"</td></tr>").join("")+"</table>";
if(d.shape_drift.length)h+="<br><table><tr><th>Shape drift</th><th>Fields (- removed, + added, ~ type changed)</th></tr>"+d.shape_drift.map(s=>"<tr><td class=ep>"+esc(s.endpoint)+"</td><td><pre>"+esc([...s.removed.map(p=>"- "+p),...s.added.map(p=>"+ "+p),...s.changed.map(p=>"~ "+p)].join("\\n"))+"</pre></td></tr>").join("")+"</table>";
h+="<br><table><tr><th>Metric</th><th>Baseline</th><th>Candidate</th><th>Change</th></tr>"+[["p50 latency (ms)",d.latency.p50_ms],["p95 latency (ms)",d.latency.p95_ms],["mean response (B)",d.mean_response_bytes]].map(([k,v])=>"<tr><td>"+k+'</td><td class="n">'+fmt(v.baseline)+'</td><td class="n">'+fmt(v.candidate)+'</td><td class="n">'+(v.change_pct>0?"+":"")+fmt(v.change_pct,1)+"%</td></tr>").join("")+"</table></section>";
$("diff").innerHTML=h;}
if(D.chaos){const c=D.chaos;$("chaos").innerHTML="<section><h2>Chaos: "+c.calls+" calls</h2><table><tr><th>Fault</th><th>Count</th></tr>"+
Object.entries(c.counts||{}).map(([k,v])=>"<tr><td>"+esc(k)+'</td><td class="n">'+v+"</td></tr>").join("")+"</table><br><table><tr><th>Call</th><th>Endpoint</th><th>Fault</th><th>Detail</th></tr>"+
(c.events||[]).filter(e=>e.fault!=="latency").slice(0,200).map(e=>'<tr><td class="n">'+e.call+"</td><td class=ep>"+esc(e.endpoint)+"</td><td>"+esc(e.fault)+"</td><td>"+esc(e.detail)+"</td></tr>").join("")+"</table></section>";}
$("foot").textContent="Generated by mcp-vcr "+D.version+" · self-contained, no network access required";
</script>
</body>
</html>
"""
