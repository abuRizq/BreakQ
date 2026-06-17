"""QSIM rendering — console table + the three artifact tiers.

A QSIM evaluation is a meta-analysis (many backtests), not a single backtest, so
it gets its own run-workspace ``mode="qsim"`` under ``runs/<run_id>/`` with the
familiar Separation-of-Consumption-Concerns layout:

    machine/qsim.json          full result incl. every engine's granular details
    agent/qsim_summary.json    compact (~few KB) verdict telemetry for an LLM
    human/qsim_report.md       narrative executive review

This mirrors ``breakq.artifacts.finalize_backtest`` so QSIM runs are discoverable
through the same ``runs/index.jsonl`` / ``latest.json`` machinery.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from .matrix import FRAGILE, IMMUNE, QSIMReport
from .result import FAIL, PASS, SKIP, WARN

log = logging.getLogger(__name__)

_VERDICT_STYLE = {PASS: "green", WARN: "yellow", FAIL: "red", SKIP: "dim"}
_OVERALL_STYLE = {"IMMUNE": "bold green", "CONDITIONAL": "bold yellow",
                  "FRAGILE": "bold red", "INCONCLUSIVE": "dim"}
_VERDICT_MARK = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL", SKIP: "----"}


def render_console(report: QSIMReport, console) -> None:
    """Pretty-print the matrix to a rich console."""
    from rich.panel import Panel
    from rich.table import Table

    b = report.baseline
    base_line = (
        f"baseline: {b.get('n_trades', 0)} trades | "
        f"Sharpe {b.get('sharpe', 0):.2f} | PF {b.get('profit_factor', 0):.2f} | "
        f"ret {b.get('total_return', 0) * 100:+.1f}% | maxDD {b.get('max_drawdown', 0) * 100:.1f}%"
    )
    ctx = report.context
    head = (
        f"[bold]QSIM — Quantitative Stress-test & Structural Immunity Matrix[/bold]\n"
        f"{len(ctx.get('symbols', []))} assets | {ctx.get('timeframe', '?')} | "
        f"{ctx.get('n_bars', 0)} bars | strategies: {', '.join(ctx.get('strategies', []))}\n"
        f"{base_line}"
    )
    console.print(Panel(head, expand=False))

    table = Table(title="Structural Immunity Matrix", show_lines=False)
    table.add_column("engine")
    table.add_column("verdict", justify="center")
    table.add_column("score", justify="right")
    table.add_column("finding")
    for e in report.engines:
        style = _VERDICT_STYLE.get(e.verdict, "white")
        table.add_row(
            e.engine,
            f"[{style}]{_VERDICT_MARK.get(e.verdict, e.verdict)}[/{style}]",
            f"{e.score:.2f}",
            e.headline,
        )
    console.print(table)

    ov_style = _OVERALL_STYLE.get(report.overall, "white")
    console.print(
        f"\n[{ov_style}]OVERALL: {report.overall}[/{ov_style}]  "
        f"(immunity score {report.score:.2f}, {report.elapsed_s:.1f}s)"
    )
    if report.overall == FRAGILE:
        console.print("[red]One or more engines flagged the strategy as fragile / over-fit. "
                      "Do not trust the headline result until resolved.[/red]")
    elif report.overall == IMMUNE:
        console.print("[green]All engines passed: the edge is robust to parameter noise, "
                      "out-of-sample, asset-distributed, and statistically significant.[/green]")


def render_markdown(report: QSIMReport) -> str:
    """Render a narrative human-tier report."""
    b = report.baseline
    ctx = report.context
    lines: list = []
    lines.append("# QSIM — Quantitative Stress-test & Structural Immunity Matrix\n")
    lines.append(f"**Overall verdict: `{report.overall}`** — immunity score "
                 f"{report.score:.2f} (computed in {report.elapsed_s:.1f}s).\n")
    lines.append("## Context\n")
    lines.append(f"- Universe: {', '.join(ctx.get('symbols', []))}")
    lines.append(f"- Timeframe: {ctx.get('timeframe', '?')} | bars: {ctx.get('n_bars', 0)}")
    lines.append(f"- Strategies: {', '.join(ctx.get('strategies', []))}")
    lines.append(f"- Generated: {report.created}\n")

    lines.append("## Baseline\n")
    lines.append("| metric | value |")
    lines.append("| --- | ---: |")
    fmt = {
        "n_trades": ("trades", lambda v: f"{v}"),
        "sharpe": ("Sharpe", lambda v: f"{v:.2f}"),
        "sortino": ("Sortino", lambda v: f"{v:.2f}"),
        "profit_factor": ("profit factor", lambda v: f"{v:.2f}"),
        "total_return": ("total return", lambda v: f"{v*100:+.1f}%"),
        "max_drawdown": ("max drawdown", lambda v: f"{v*100:.1f}%"),
        "calmar": ("Calmar", lambda v: f"{v:.2f}"),
        "win_rate": ("win rate", lambda v: f"{v*100:.1f}%"),
        "avg_r": ("avg R", lambda v: f"{v:+.2f}"),
    }
    for key, (label, f) in fmt.items():
        if b.get(key) is not None:
            lines.append(f"| {label} | {f(b[key])} |")
    lines.append("")

    lines.append("## Engine verdicts\n")
    lines.append("| engine | verdict | score | finding |")
    lines.append("| --- | :---: | ---: | --- |")
    for e in report.engines:
        lines.append(f"| {e.engine} | `{e.verdict}` | {e.score:.2f} | {e.headline} |")
    lines.append("")

    for e in report.engines:
        lines.append(f"### {e.engine} — `{e.verdict}`\n")
        for r in e.reasons:
            lines.append(f"- {r}")
        if e.metrics:
            lines.append("\n```json")
            lines.append(json.dumps(e.metrics, indent=2, default=str))
            lines.append("```")
        lines.append("")

    lines.append("---")
    lines.append("_QSIM is a research/educational anti-overfitting firewall; "
                 "it validates robustness, not future returns._")
    return "\n".join(lines)


def write_workspace(report: QSIMReport, runs_dir: str) -> dict:
    """Write the three tiers + manifest into a fresh ``runs/<id>/`` and register it.

    Returns the artifact map.  Imported lazily so the QSIM package has no hard
    dependency on the artifacts subsystem at import time.
    """
    from ..artifacts import RunWorkspace

    ws = RunWorkspace(runs_dir, mode="qsim")

    machine = ws.machine("qsim.json")
    machine.write_text(json.dumps(report.to_dict(), indent=2, default=str), encoding="utf-8")

    agent = ws.agent("qsim_summary.json")
    agent.write_text(json.dumps(report.summary(), indent=2, default=str), encoding="utf-8")

    human = ws.human("qsim_report.md")
    human.write_text(render_markdown(report), encoding="utf-8")

    artifacts = {
        "machine": {"qsim": ws.relpath(machine)},
        "agent": {"summary": ws.relpath(agent)},
        "human": {"report": ws.relpath(human)},
    }
    manifest = {
        "run_id": ws.run_id,
        "mode": "qsim",
        "kind": "qsim",
        "created": report.created,
        "overall": report.overall,
        "score": report.score,
        "context": report.context,
        "baseline": report.baseline,
        "verdicts": {e.key: e.verdict for e in report.engines},
        "artifacts": artifacts,
    }
    ws.write_manifest(manifest)
    ws.register({
        "kind": "qsim",
        "overall": report.overall,
        "score": report.score,
        "verdicts": {e.key: e.verdict for e in report.engines},
    })
    log.info("qsim workspace written to %s", ws.root)
    return {"root": str(ws.root), "artifacts": artifacts, "run_id": ws.run_id}
