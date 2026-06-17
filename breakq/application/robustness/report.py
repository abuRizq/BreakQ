"""Robustness Framework rendering — console table + the three artifact tiers.

A unified robustness evaluation folds three meta-analyses (QSIM, MOFP, WFO-CV)
into one verdict, so it gets its own run-workspace ``mode="robustness"`` under
``runs/<run_id>/`` with the familiar Separation-of-Consumption-Concerns layout:

    machine/robustness.json          full folded result incl. every protocol's
                                     granular ``to_dict`` payload
    agent/robustness_summary.json    compact verdict + per-protocol summaries
    human/robustness_report.md       narrative executive review

This mirrors the per-protocol reporters so unified runs are discoverable through
the same ``runs/index.jsonl`` / ``latest.json`` machinery.
"""
from __future__ import annotations

import json
import logging

from .framework import (
    CERTIFIED,
    CONDITIONAL,
    FRAGILE,
    NON_VIABLE,
    ROBUST,
    RobustnessReport,
)
from .result import FAIL, PASS, SKIP, WARN

log = logging.getLogger(__name__)

_GATE_STYLE = {PASS: "green", WARN: "yellow", FAIL: "red", SKIP: "dim"}
_GATE_MARK = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL", SKIP: "----"}
_FINAL_STYLE = {
    CERTIFIED: "bold green",
    ROBUST: "green",
    CONDITIONAL: "bold yellow",
    FRAGILE: "bold red",
    NON_VIABLE: "bold red",
    "INCONCLUSIVE": "dim",
}


def render_console(report: RobustnessReport, console) -> None:
    """Pretty-print the unified verdict to a rich console."""
    from rich.panel import Panel
    from rich.table import Table

    ctx = report.context
    head = (
        f"[bold]Robustness Framework — unified validation verdict[/bold]\n"
        f"{ctx.get('n_symbols', 0)} assets | {ctx.get('timeframe', '?')} | "
        f"strategies: {', '.join(ctx.get('strategies', []))}\n"
        f"protocols: {', '.join(ctx.get('protocols_run', [])) or '(none)'}"
    )
    console.print(Panel(head, expand=False))

    table = Table(title="Validation Protocols", show_lines=False)
    table.add_column("protocol")
    table.add_column("native verdict")
    table.add_column("gate", justify="center")
    table.add_column("score", justify="right")
    table.add_column("finding")
    for g in report.gates:
        style = _GATE_STYLE.get(g.gate, "white")
        table.add_row(
            g.protocol,
            g.native_verdict,
            f"[{style}]{_GATE_MARK.get(g.gate, g.gate)}[/{style}]",
            f"{g.score:.0f}",
            g.headline,
        )
    console.print(table)

    fstyle = _FINAL_STYLE.get(report.final_verdict, "white")
    console.print(
        f"\n[{fstyle}]VERDICT: {report.final_verdict}[/{fstyle}]  "
        f"(robustness index {report.robustness_index:.0f}/100, {report.elapsed_s:.1f}s)"
    )
    if report.fragile or report.non_viable:
        console.print("[red]The strategy did not clear the robustness bar — see the "
                      "flagged gate(s) above. Do not trust the headline result.[/red]")
    elif report.certified:
        console.print("[green]Certified: robust to parameter noise, holistically "
                      "healthy, and temporally validated across unseen periods.[/green]")


def render_markdown(report: RobustnessReport) -> str:
    """Render a narrative human-tier executive review."""
    ctx = report.context
    lines: list = []
    lines.append("# Robustness Framework — Unified Validation Verdict\n")
    lines.append(f"**Verdict: `{report.final_verdict}`** — composite robustness index "
                 f"{report.robustness_index:.0f}/100 (computed in {report.elapsed_s:.1f}s).\n")
    lines.append("## Context\n")
    lines.append(f"- Universe: {', '.join(ctx.get('symbols', []))}")
    lines.append(f"- Timeframe: {ctx.get('timeframe', '?')} | assets: {ctx.get('n_symbols', 0)}")
    lines.append(f"- Strategies: {', '.join(ctx.get('strategies', []))}")
    lines.append(f"- Protocols run: {', '.join(ctx.get('protocols_run', [])) or '(none)'}")
    lines.append(f"- Generated: {report.created}\n")

    lines.append("## Protocol gates\n")
    lines.append("| protocol | native verdict | gate | score | finding |")
    lines.append("| --- | --- | :---: | ---: | --- |")
    for g in report.gates:
        lines.append(f"| {g.protocol} | {g.native_verdict} | `{g.gate}` | "
                     f"{g.score:.0f} | {g.headline} |")
    lines.append("")

    lines.append("## How the verdict was reached\n")
    for r in report.reasons:
        lines.append(f"- {r}")
    lines.append("")

    lines.append("---")
    lines.append("_The Robustness Framework folds QSIM (structural immunity), MOFP "
                 "(holistic health) and WFO-CV (temporal isolation) into one verdict. "
                 "It is a research/educational firewall; it validates robustness, not "
                 "future returns._")
    return "\n".join(lines)


def write_workspace(report: RobustnessReport, runs_dir: str) -> dict:
    """Write the three tiers + manifest into a fresh ``runs/<id>/`` and register it.

    Imported lazily so the package has no hard dependency on the artifacts
    subsystem at import time (matching the per-protocol reporters).
    """
    from ..artifacts import RunWorkspace

    ws = RunWorkspace(runs_dir, mode="robustness")

    machine = ws.machine("robustness.json")
    machine.write_text(json.dumps(report.to_dict(), indent=2, default=str), encoding="utf-8")

    agent = ws.agent("robustness_summary.json")
    agent.write_text(json.dumps(report.summary(), indent=2, default=str), encoding="utf-8")

    human = ws.human("robustness_report.md")
    human.write_text(render_markdown(report), encoding="utf-8")

    artifacts = {
        "machine": {"robustness": ws.relpath(machine)},
        "agent": {"summary": ws.relpath(agent)},
        "human": {"report": ws.relpath(human)},
    }
    verdicts = {g.key: g.native_verdict for g in report.gates}
    manifest = {
        "run_id": ws.run_id,
        "mode": "robustness",
        "kind": "robustness",
        "created": report.created,
        "final_verdict": report.final_verdict,
        "robustness_index": report.robustness_index,
        "context": report.context,
        "gates": {g.key: g.gate for g in report.gates},
        "verdicts": verdicts,
        "artifacts": artifacts,
    }
    ws.write_manifest(manifest)
    ws.register({
        "kind": "robustness",
        "final_verdict": report.final_verdict,
        "robustness_index": report.robustness_index,
        "gates": {g.key: g.gate for g in report.gates},
    })
    log.info("robustness workspace written to %s", ws.root)
    return {"root": str(ws.root), "artifacts": artifacts, "run_id": ws.run_id}
