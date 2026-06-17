"""Engine 4 — Institutional Reporting & Audit Engine (the Executive Tear-Sheet).

Synthesizes the Walk-Forward, Purged-CV/Bias-Audit and CPCV gates into one
board-ready document.  It writes the familiar Separation-of-Consumption-Concerns
run workspace (``mode="wfocv"``) so the protocol is discoverable through the same
``runs/index.jsonl`` / ``latest.json`` machinery as every other run:

    machine/wfocv.json          full result incl. every fold, path distribution & bias log
    agent/wfocv_summary.json    compact verdict telemetry for an LLM
    human/wfocv_report.md       narrative committee memo
    human/tearsheet.html        self-contained executive tear-sheet (inline SVG, no JS)

The tear-sheet leads with the deterministic Final Verdict and aggregates the
out-of-sample Sharpe distribution (CPCV), the walk-forward degradation/stability
matrix, and the bias log — leaving zero ambiguity for the investment committee.
"""
from __future__ import annotations

import html
import json
import logging

import numpy as np

from .protocol import WFOCVReport
from .result import (
    DEPLOYABLE,
    FAIL,
    INSTITUTIONAL,
    OVERFIT,
    PASS,
    ROBUST,
    SKIP,
    WARN,
    WEAK,
)

log = logging.getLogger(__name__)

_VERDICT_STYLE = {PASS: "green", WARN: "yellow", FAIL: "red", SKIP: "dim"}
_VERDICT_MARK = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL", SKIP: "----"}
_FINAL_STYLE = {
    INSTITUTIONAL: "bold green", ROBUST: "green", DEPLOYABLE: "yellow",
    WEAK: "bold red", OVERFIT: "bold red", "INCONCLUSIVE": "dim",
}
_FINAL_HEX = {
    INSTITUTIONAL: "#2bb673", ROBUST: "#46c98b", DEPLOYABLE: "#d4a72c",
    WEAK: "#e0833d", OVERFIT: "#e74141", "INCONCLUSIVE": "#8b949e",
}


# ──────────────────────────────── console ──────────────────────────────────
def render_console(report: WFOCVReport, console) -> None:
    from rich.panel import Panel
    from rich.table import Table

    b = report.baseline
    ctx = report.context
    base_line = (
        f"baseline: {b.get('n_trades', 0)} trades | Sharpe {b.get('sharpe', 0):.2f} | "
        f"PF {b.get('profit_factor', 0):.2f} | ret {b.get('total_return', 0)*100:+.1f}% | "
        f"maxDD {b.get('max_drawdown', 0)*100:.1f}%"
    )
    head = (
        f"[bold]WFO-CV - Hybrid Cross-Validation & Temporal Isolation[/bold]\n"
        f"{len(ctx.get('symbols', []))} assets | {ctx.get('timeframe', '?')} | "
        f"{ctx.get('n_bars', 0)} bars (~{ctx.get('span_months', 0):.0f} mo) | "
        f"strategies: {', '.join(ctx.get('strategies', []))}\n{base_line}"
    )
    console.print(Panel(head, expand=False))

    table = Table(title="Temporal Isolation Gates", show_lines=False)
    table.add_column("engine")
    table.add_column("verdict", justify="center")
    table.add_column("score", justify="right")
    table.add_column("finding")
    for e in report.engines:
        style = _VERDICT_STYLE.get(e.verdict, "white")
        table.add_row(e.engine, f"[{style}]{_VERDICT_MARK.get(e.verdict, e.verdict)}[/{style}]",
                      f"{e.score:.2f}", e.headline)
    console.print(table)

    fv_style = _FINAL_STYLE.get(report.final_verdict, "white")
    console.print(
        f"\n[{fv_style}]FINAL VERDICT: {report.final_verdict}[/{fv_style}]  "
        f"(robustness index {report.robustness_index:.0f}/100, {report.elapsed_s:.1f}s)"
    )
    if report.overfit:
        console.print("[red]A temporal gate failed at a low robustness index: the edge is an "
                      "artefact of one path / curve-fit. Do NOT allocate capital.[/red]")
    elif report.final_verdict == INSTITUTIONAL:
        console.print("[green]Edge persists forward in time, is bias-audited significant, and is "
                      "robust across thousands of recombined histories.[/green]")


# ──────────────────────────────── markdown ─────────────────────────────────
def render_markdown(report: WFOCVReport) -> str:
    b = report.baseline
    ctx = report.context
    L: list = []
    L.append("# WFO-CV — Hybrid Cross-Validation & Temporal Isolation Report\n")
    L.append(f"**Final verdict: `{report.final_verdict}`** — robustness index "
             f"{report.robustness_index:.0f}/100 (computed in {report.elapsed_s:.1f}s).\n")
    L.append("## Context\n")
    L.append(f"- Universe: {', '.join(ctx.get('symbols', []))}")
    L.append(f"- Timeframe: {ctx.get('timeframe', '?')} | bars: {ctx.get('n_bars', 0)} "
             f"(~{ctx.get('span_months', 0):.0f} months)")
    L.append(f"- Period: {ctx.get('period', ['?', '?'])[0]} → {ctx.get('period', ['?', '?'])[1]}")
    L.append(f"- Strategies: {', '.join(ctx.get('strategies', []))}")
    L.append(f"- Generated: {report.created}\n")

    L.append("## Baseline (full sample)\n")
    L.append("| metric | value |")
    L.append("| --- | ---: |")
    fmt = {
        "n_trades": ("trades", lambda v: f"{v}"),
        "sharpe": ("Sharpe", lambda v: f"{v:.2f}"),
        "profit_factor": ("profit factor", lambda v: f"{v:.2f}"),
        "total_return": ("total return", lambda v: f"{v*100:+.1f}%"),
        "max_drawdown": ("max drawdown", lambda v: f"{v*100:.1f}%"),
        "win_rate": ("win rate", lambda v: f"{v*100:.1f}%"),
        "avg_r": ("avg R", lambda v: f"{v:+.2f}"),
    }
    for key, (label, f) in fmt.items():
        if b.get(key) is not None:
            L.append(f"| {label} | {f(b[key])} |")
    L.append("")

    L.append("## Gate verdicts\n")
    L.append("| gate | verdict | score | finding |")
    L.append("| --- | :---: | ---: | --- |")
    for e in report.engines:
        L.append(f"| {e.engine} | `{e.verdict}` | {e.score:.2f} | {e.headline} |")
    L.append("")

    by_key = report.by_key()
    wf = by_key.get("walkforward")
    if wf and wf.details.get("folds"):
        L.append("## Walk-Forward Degradation / Stability Matrix\n")
        L.append("| fold | test window | IS | OOS | OOS trades | OOS ret | OOS avg-R |")
        L.append("| ---: | --- | ---: | ---: | ---: | ---: | ---: |")
        for f in wf.details["folds"]:
            tw = f.get("test", ["", ""])
            L.append(f"| {f['fold']} | {str(tw[0])[:10]}→{str(tw[1])[:10]} | "
                     f"{f['is_metric']:.2f} | {f['oos_metric']:.2f} | {f['oos_trades']} | "
                     f"{f['oos_return']*100:+.1f}% | {f['oos_avg_r']:+.2f} |")
        L.append("")

    cp = by_key.get("cpcv")
    if cp and cp.metrics.get("n_paths"):
        m = cp.metrics
        L.append("## CPCV — Out-of-Sample Distribution\n")
        L.append(f"- Paths: **{m['n_paths']}** ({m['n_combinatorial']} combinatorial + "
                 f"{m['n_bootstrap']} block-bootstrap) from {m['n_groups']} purged real blocks.")
        L.append(f"- Median path Sharpe: **{m['median_sharpe']:.2f}** | "
                 f"profitable paths: **{m['profitable_fraction']*100:.0f}%**")
        sd = m.get("sharpe_dist", {})
        if sd.get("n"):
            L.append(f"- Sharpe fan: p5 {sd.get('p5', 0):.2f} · p25 {sd.get('p25', 0):.2f} · "
                     f"p50 {sd.get('p50', 0):.2f} · p75 {sd.get('p75', 0):.2f} · p95 {sd.get('p95', 0):.2f}")
        L.append(f"- Tail Max-DD: p5 {m['p5_max_drawdown']*100:.0f}% · "
                 f"CVaR5 {m['cvar5_max_drawdown']*100:.0f}%")
        L.append("")

    pc = by_key.get("purged_cv")
    if pc and pc.details.get("bias_log"):
        L.append("## Bias Audit Log\n")
        L.append(f"- PSR {pc.metrics.get('psr', 0):.2f} · DSR {pc.metrics.get('dsr', 0):.2f} "
                 f"(≈{pc.metrics.get('n_trials', 0)} trials)")
        for entry in pc.details["bias_log"]:
            L.append(f"- {entry}")
        L.append("")

    L.append("## Gate rationale\n")
    for e in report.engines:
        L.append(f"### {e.engine} — `{e.verdict}`\n")
        for r in e.reasons:
            L.append(f"- {r}")
        L.append("")

    L.append("---")
    L.append("_WFO-CV is a research/educational validation firewall; it certifies robustness to "
             "time, bias and path, not future returns._")
    return "\n".join(L)


# ──────────────────────────────── HTML tear-sheet ──────────────────────────
def _hist_svg(values, lo=None, hi=None, bins=24, width=620, height=150, color="#2bb673") -> str:
    v = np.asarray(values, dtype=float)
    v = v[np.isfinite(v)]
    if len(v) < 2:
        return "<p>insufficient distribution data</p>"
    lo = float(v.min()) if lo is None else lo
    hi = float(v.max()) if hi is None else hi
    if hi <= lo:
        hi = lo + 1.0
    counts, edges = np.histogram(v, bins=bins, range=(lo, hi))
    cmax = max(1, int(counts.max()))
    pad = 8
    bw = (width - 2 * pad) / bins
    bars = []
    for i, ct in enumerate(counts):
        h = (ct / cmax) * (height - 2 * pad)
        x = pad + i * bw
        y = height - pad - h
        bars.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(1.0, bw-1):.1f}" '
                    f'height="{h:.1f}" fill="{color}" opacity="0.85"/>')
    # zero reference line
    zero = ""
    if lo < 0 < hi:
        zx = pad + (0 - lo) / (hi - lo) * (width - 2 * pad)
        zero = (f'<line x1="{zx:.1f}" y1="{pad}" x2="{zx:.1f}" y2="{height-pad}" '
                f'stroke="#e74141" stroke-dasharray="3 3" stroke-width="1"/>')
    return (f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" '
            f'aria-label="distribution">{"".join(bars)}{zero}</svg>')


def _matrix_rows(folds) -> str:
    out = []
    for f in folds:
        oos = f["oos_metric"]
        cls = "pos" if oos > 0 else "neg"
        tw = f.get("test", ["", ""])
        out.append(
            f"<tr><td>{f['fold']}</td><td>{str(tw[0])[:10]}→{str(tw[1])[:10]}</td>"
            f"<td>{f['is_metric']:.2f}</td><td class='{cls}'>{oos:.2f}</td>"
            f"<td>{f['oos_trades']}</td><td class='{_cls(f['oos_return']>0)}'>"
            f"{f['oos_return']*100:+.1f}%</td><td class='{_cls(f['oos_avg_r']>0)}'>"
            f"{f['oos_avg_r']:+.2f}</td></tr>"
        )
    return "\n".join(out) or "<tr><td colspan=7>no evaluable folds</td></tr>"


def _cls(good: bool) -> str:
    return "pos" if good else "neg"


def build_tearsheet_html(report: WFOCVReport) -> str:
    b = report.baseline
    ctx = report.context
    by_key = report.by_key()
    fv = report.final_verdict
    fv_hex = _FINAL_HEX.get(fv, "#8b949e")

    gate_rows = "\n".join(
        f"<tr><td>{html.escape(e.engine)}</td>"
        f"<td><span class='pill {_pill(e.verdict)}'>{_VERDICT_MARK.get(e.verdict, e.verdict)}</span></td>"
        f"<td>{e.score:.2f}</td><td>{html.escape(e.headline)}</td></tr>"
        for e in report.engines
    )

    kpis = "\n".join([
        _kpi("Robustness Index", f"{report.robustness_index:.0f}/100", report.robustness_index >= 65),
        _kpi("Baseline Sharpe", f"{b.get('sharpe', 0):.2f}", b.get('sharpe', 0) > 1.0),
        _kpi("Baseline PF", f"{b.get('profit_factor', 0):.2f}", b.get('profit_factor', 0) > 1.0),
        _kpi("Max Drawdown", f"{b.get('max_drawdown', 0)*100:.1f}%", b.get('max_drawdown', 0) > -0.20),
        _kpi("Trades", str(int(b.get('n_trades', 0)))),
        _kpi("Span", f"{ctx.get('span_months', 0):.0f} mo"),
    ])

    # WFO degradation matrix
    wf = by_key.get("walkforward")
    wf_html = ("<table><thead><tr><th>#</th><th>OOS window</th><th>IS</th><th>OOS</th>"
               "<th>trades</th><th>OOS ret</th><th>avg R</th></tr></thead><tbody>"
               + _matrix_rows(wf.details.get("folds", []) if wf else []) + "</tbody></table>") \
        if wf and wf.details.get("folds") else "<p>walk-forward not evaluable on this history.</p>"

    # CPCV distribution
    cp = by_key.get("cpcv")
    if cp and cp.metrics.get("n_paths"):
        m = cp.metrics
        sd = m.get("sharpe_dist", {})
        dd = m.get("max_drawdown_dist", {})
        cpcv_html = f"""
      <div class="sub2">{m['n_paths']} synthetic paths ({m['n_combinatorial']} combinatorial +
        {m['n_bootstrap']} block-bootstrap) from {m['n_groups']} purged real blocks (k={m['test_groups']}).</div>
      <div class="dist-grid">
        <div><div class="dist-h">OOS Sharpe distribution</div>{_hist_svg(_fan(sd))}
          <div class="fan">p5 {sd.get('p5',0):.2f} · p50 <b>{sd.get('p50',0):.2f}</b> · p95 {sd.get('p95',0):.2f}</div></div>
        <div><div class="dist-h">Path Max-Drawdown distribution</div>{_hist_svg(_fan(dd), color="#e74141")}
          <div class="fan">p5 {dd.get('p5',0)*100:.0f}% · p50 <b>{dd.get('p50',0)*100:.0f}%</b> · p95 {dd.get('p95',0)*100:.0f}%</div></div>
      </div>
      <div class="sub2">median Sharpe <b>{m['median_sharpe']:.2f}</b> ·
        {m['profitable_fraction']*100:.0f}% of paths profitable ·
        tail (p5) Max-DD {m['p5_max_drawdown']*100:.0f}% · CVaR5 {m['cvar5_max_drawdown']*100:.0f}%</div>"""
    else:
        cpcv_html = "<p>CPCV not evaluable on this history.</p>"

    # Bias log
    pc = by_key.get("purged_cv")
    if pc:
        bias_items = "\n".join(f"<li>{html.escape(x)}</li>" for x in pc.details.get("bias_log", []))
        bias_html = (f"<div class='sub2'>PSR <b>{pc.metrics.get('psr',0):.2f}</b> · "
                     f"DSR <b>{pc.metrics.get('dsr',0):.2f}</b> "
                     f"(≈{pc.metrics.get('n_trials',0)}-trial deflation)</div>"
                     f"<ul>{bias_items or '<li>no bias flags</li>'}</ul>")
    else:
        bias_html = "<p>bias audit not run.</p>"

    rationale = "\n".join(
        f"<div class='rat'><b>{html.escape(e.engine)}</b> "
        f"<span class='pill {_pill(e.verdict)}'>{_VERDICT_MARK.get(e.verdict, e.verdict)}</span>"
        f"<ul>{''.join(f'<li>{html.escape(r)}</li>' for r in e.reasons)}</ul></div>"
        for e in report.engines
    )

    period = f"{str(ctx.get('period', ['?'])[0])[:10]} → {str(ctx.get('period', ['?', '?'])[-1])[:10]}"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WFO-CV Tear-Sheet — {html.escape(fv)}</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ font-family: -apple-system, Segoe UI, Roboto, sans-serif; margin: 0;
          background: #0e1116; color: #e6edf3; }}
  .wrap {{ max-width: 1000px; margin: 0 auto; padding: 28px 20px 60px; }}
  h1 {{ font-size: 20px; margin: 0 0 2px; }}
  .sub {{ color: #8b949e; font-size: 13px; margin-bottom: 18px; }}
  .sub2 {{ color: #aeb7c2; font-size: 13px; margin: 8px 0; }}
  .verdict {{ display:flex; align-items:center; gap:16px; background:#161b22;
              border:1px solid #21262d; border-left:6px solid {fv_hex};
              border-radius:10px; padding:16px 18px; margin-bottom:18px; }}
  .verdict .big {{ font-size:26px; font-weight:700; color:{fv_hex}; }}
  .verdict .idx {{ font-size:13px; color:#8b949e; }}
  .grid {{ display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px; }}
  .kpi {{ background: #161b22; border: 1px solid #21262d; border-radius: 10px; padding: 12px; }}
  .kpi-label {{ color: #8b949e; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }}
  .kpi-value {{ font-size: 19px; font-weight: 600; margin-top: 5px; }}
  .pos {{ color: #2bb673; }} .neg {{ color: #e74141; }}
  .card {{ background: #161b22; border: 1px solid #21262d; border-radius: 10px;
           padding: 16px 18px; margin-top: 20px; }}
  .card h2 {{ font-size: 13px; text-transform: uppercase; letter-spacing: .04em;
              color: #8b949e; margin: 0 0 12px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #21262d; }}
  th {{ color: #8b949e; font-weight: 500; }}
  .pill {{ padding:2px 8px; border-radius:10px; font-size:11px; font-weight:600; }}
  .pill.pass {{ background:#143d2b; color:#2bb673; }}
  .pill.warn {{ background:#3d340f; color:#d4a72c; }}
  .pill.fail {{ background:#3d1717; color:#e74141; }}
  .pill.skip {{ background:#21262d; color:#8b949e; }}
  .dist-grid {{ display:grid; grid-template-columns:1fr 1fr; gap:18px; }}
  .dist-h {{ color:#8b949e; font-size:12px; margin-bottom:4px; }}
  .fan {{ color:#aeb7c2; font-size:12px; margin-top:4px; }}
  .rat {{ margin-bottom:10px; }} .rat ul {{ margin:4px 0 0; }}
  ul {{ padding-left: 18px; line-height: 1.6; font-size: 13px; }}
  footer {{ color: #6e7681; font-size: 12px; margin-top: 28px; }}
</style></head>
<body><div class="wrap">
  <h1>WFO-CV — Hybrid Cross-Validation &amp; Temporal Isolation</h1>
  <div class="sub">{len(ctx.get('symbols', []))} assets · {ctx.get('timeframe','?')} ·
    {ctx.get('n_bars',0)} bars (~{ctx.get('span_months',0):.0f} mo) · {period} ·
    strategies: {html.escape(', '.join(ctx.get('strategies', [])))}</div>

  <div class="verdict">
    <div><div class="big">{html.escape(fv)}</div>
    <div class="idx">composite robustness index {report.robustness_index:.0f}/100 ·
      computed in {report.elapsed_s:.1f}s</div></div>
  </div>

  <div class="grid">{kpis}</div>

  <div class="card"><h2>Temporal Isolation Gates</h2>
    <table><thead><tr><th>gate</th><th>verdict</th><th>score</th><th>finding</th></tr></thead>
    <tbody>{gate_rows}</tbody></table></div>

  <div class="card"><h2>CPCV — Out-of-Sample Distribution</h2>{cpcv_html}</div>

  <div class="card"><h2>Walk-Forward Degradation / Stability Matrix</h2>{wf_html}</div>

  <div class="card"><h2>Bias Audit Log</h2>{bias_html}</div>

  <div class="card"><h2>Gate Rationale</h2>{rationale}</div>

  <footer>Generated by BreakQ · WFO-CV · human tier · machine data in <code>machine/wfocv.json</code>.
    Research/educational firewall — certifies robustness to time, bias and path, not future returns.</footer>
</div></body></html>"""


def _fan(dist: dict) -> list:
    """Reconstruct a small representative sample from a percentile summary so the
    histogram has shape even though we store only the summary in the agent tier."""
    if not dist or not dist.get("n"):
        return []
    pts = []
    for p in (5, 25, 50, 75, 95):
        key = f"p{p}"
        if key in dist:
            # weight the median region more heavily for a bell-ish shape
            reps = 3 if p in (25, 50, 75) else 1
            pts.extend([dist[key]] * reps)
    return pts


def _pill(verdict: str) -> str:
    return {PASS: "pass", WARN: "warn", FAIL: "fail", SKIP: "skip"}.get(verdict, "skip")


def _kpi(label: str, value: str, good: bool | None = None) -> str:
    cls = "" if good is None else _cls(good)
    return (f'<div class="kpi"><div class="kpi-label">{html.escape(label)}</div>'
            f'<div class="kpi-value {cls}">{html.escape(value)}</div></div>')


# ──────────────────────────────── workspace ────────────────────────────────
def write_workspace(report: WFOCVReport, runs_dir: str) -> dict:
    """Write the three tiers + the HTML tear-sheet + manifest into a fresh
    ``runs/<id>/`` and register it for O(1) discovery."""
    from ..artifacts import RunWorkspace

    ws = RunWorkspace(runs_dir, mode="wfocv")

    machine = ws.machine("wfocv.json")
    machine.write_text(json.dumps(report.to_dict(), indent=2, default=str), encoding="utf-8")

    agent = ws.agent("wfocv_summary.json")
    agent.write_text(json.dumps(report.summary(), indent=2, default=str), encoding="utf-8")

    human_md = ws.human("wfocv_report.md")
    human_md.write_text(render_markdown(report), encoding="utf-8")

    tearsheet = ws.human("tearsheet.html")
    tearsheet.write_text(build_tearsheet_html(report), encoding="utf-8")

    artifacts = {
        "machine": {"wfocv": ws.relpath(machine)},
        "agent": {"summary": ws.relpath(agent)},
        "human": {"report": ws.relpath(human_md), "tearsheet": ws.relpath(tearsheet)},
    }
    manifest = {
        "run_id": ws.run_id,
        "mode": "wfocv",
        "kind": "wfocv",
        "created": report.created,
        "final_verdict": report.final_verdict,
        "robustness_index": report.robustness_index,
        "context": report.context,
        "baseline": report.baseline,
        "verdicts": {e.key: e.verdict for e in report.engines},
        "artifacts": artifacts,
    }
    ws.write_manifest(manifest)
    ws.register({
        "kind": "wfocv",
        "final_verdict": report.final_verdict,
        "robustness_index": report.robustness_index,
        "verdicts": {e.key: e.verdict for e in report.engines},
    })
    log.info("wfocv workspace written to %s", ws.root)
    return {"root": str(ws.root), "artifacts": artifacts, "run_id": ws.run_id}
