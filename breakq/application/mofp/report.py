"""MOFP rendering — console table + the three artifact tiers.

A fitness evaluation produces a ``mode="mofp"`` run workspace under
``runs/<run_id>/`` with the familiar Separation-of-Consumption-Concerns layout:

    machine/mofp.json          full report incl. every component + penalty pillar
    agent/mofp_summary.json    compact verdict telemetry for an LLM
    human/mofp_report.md       narrative executive "health" review

This mirrors the QSIM and backtest writers so MOFP runs are discoverable through
the same ``runs/index.jsonl`` / ``latest.json`` machinery.
"""
from __future__ import annotations

import json
import logging

from .engine import ACCEPTABLE, HEALTHY, NON_VIABLE, REJECTED, WEAK, FitnessReport

log = logging.getLogger(__name__)

_STATUS_STYLE = {
    HEALTHY: "bold green", ACCEPTABLE: "green", WEAK: "yellow",
    REJECTED: "bold red", NON_VIABLE: "bold red",
}
_CAT_LABEL = {
    "growth": "Growth",
    "capital_protection": "Capital Protection",
    "operational_health": "Operational Health",
}


def render_console(report: FitnessReport, console) -> None:
    """Pretty-print the fitness verdict to a rich console."""
    from rich.panel import Panel
    from rich.table import Table

    inp = report.inputs
    head = (
        f"[bold]MOFP — Multi-Objective Fitness & Penalty Engine[/bold]\n"
        f"{inp.get('trades', 0)} trades | CAGR {inp.get('cagr', 0)*100:+.1f}% | "
        f"PF {inp.get('profit_factor', 0):.2f} | maxDD {inp.get('max_drawdown', 0)*100:.1f}% | "
        f"win {inp.get('win_rate', 0)*100:.1f}% | avg R {inp.get('avg_r', 0):+.2f}"
    )
    console.print(Panel(head, expand=False))

    # Category scorecard
    cat_table = Table(title="Fitness Scorecard", show_lines=False)
    cat_table.add_column("category")
    cat_table.add_column("score", justify="right")
    cat_table.add_column("components")
    for key, cat in report.categories.items():
        comps = ", ".join(
            f"{name} {c['score']*100:.0f}" for name, c in cat["components"].items())
        cat_table.add_row(_CAT_LABEL.get(key, key), f"{cat['score']*100:.0f}/100", comps)
    console.print(cat_table)

    # Kill-switches
    ks_table = Table(title="Hard Kill-Switches", show_lines=False)
    ks_table.add_column("switch")
    ks_table.add_column("status", justify="center")
    ks_table.add_column("detail")
    for k in report.kill_switches:
        mark = "[red]TRIPPED[/red]" if k["triggered"] else "[green]ok[/green]"
        ks_table.add_row(k["name"], mark, k["reason"])
    console.print(ks_table)

    # Trade-off penalties (only when a baseline was compared)
    if report.penalties is not None:
        pen = report.penalties
        pt = Table(title=f"Trade-off Degradation (penalty {pen['total_penalty']:.2f} / "
                         f"reject {pen['reject_threshold']:.2f})", show_lines=False)
        pt.add_column("pillar")
        pt.add_column("baseline", justify="right")
        pt.add_column("new", justify="right")
        pt.add_column("degr.", justify="right")
        pt.add_column("note")
        for p in pen["pillars"]:
            style = "red" if p["degradation"] > 0 else "dim"
            amp = " [red](amplified)[/red]" if p["amplified"] else ""
            pt.add_row(
                f"[{style}]{p['name']}[/{style}]",
                f"{p['baseline']:.3f}", f"{p['new']:.3f}",
                f"{p['degradation']:.2f}", p["note"] + amp,
            )
        console.print(pt)

    style = _STATUS_STYLE.get(report.status, "white")
    console.print(
        f"\n[{style}]STATUS: {report.status}[/{style}]  "
        f"(fitness {report.score:.1f}/100, grade {report.grade}"
        + (f", raw {report.raw_score:.1f} before penalty" if report.score != report.raw_score else "")
        + ")"
    )
    if report.status == NON_VIABLE:
        console.print("[red]A hard operational floor was breached — the strategy is "
                      "NON-VIABLE regardless of its headline PnL.[/red]")
    elif report.status == REJECTED:
        console.print("[red]Unbalanced trade-off vetoed: the update sacrificed a structural "
                      "pillar to chase the headline metric.[/red]")
    elif report.status == HEALTHY:
        console.print("[green]Balanced across growth, capital protection, and operational "
                      "health — no single pillar was sacrificed.[/green]")
    for r in report.reasons:
        console.print(f"  [dim]- {r}[/dim]")


def render_markdown(report: FitnessReport) -> str:
    """Render a narrative human-tier health report."""
    inp = report.inputs
    lines: list = []
    lines.append("# MOFP — Multi-Objective Fitness & Penalty Engine\n")
    lines.append(f"**Status: `{report.status}`** — fitness score "
                 f"**{report.score:.1f}/100** (grade {report.grade}).")
    if report.score != report.raw_score:
        lines.append(f"_Raw composite was {report.raw_score:.1f}; "
                     f"trade-off penalty discounted it to {report.score:.1f}._")
    lines.append("")

    lines.append("## Key metrics\n")
    lines.append("| metric | value |")
    lines.append("| --- | ---: |")
    lines.append(f"| trades | {inp.get('trades', 0)} ({inp.get('trades_per_year', 0):.0f}/yr) |")
    lines.append(f"| CAGR | {inp.get('cagr', 0)*100:+.1f}% |")
    lines.append(f"| profit factor | {inp.get('profit_factor', 0):.2f} |")
    lines.append(f"| max drawdown | {inp.get('max_drawdown', 0)*100:.1f}% |")
    lines.append(f"| drawdown duration | {inp.get('max_dd_duration_bars', 0)} bars "
                 f"({inp.get('max_dd_duration_frac', 0)*100:.0f}% of history) |")
    lines.append(f"| win rate | {inp.get('win_rate', 0)*100:.1f}% |")
    lines.append(f"| avg R | {inp.get('avg_r', 0):+.2f} |")
    lines.append(f"| top-asset PnL share | {inp.get('top_asset_share', 0)*100:.0f}% "
                 f"({inp.get('top_asset') or '-'}) |")
    lines.append("")

    lines.append("## Fitness scorecard\n")
    lines.append("| category | score | components |")
    lines.append("| --- | ---: | --- |")
    for key, cat in report.categories.items():
        comps = ", ".join(
            f"{name} {c['score']*100:.0f}" for name, c in cat["components"].items())
        lines.append(f"| {_CAT_LABEL.get(key, key)} | {cat['score']*100:.0f}/100 | {comps} |")
    lines.append("")

    lines.append("## Hard kill-switches\n")
    lines.append("| switch | status | detail |")
    lines.append("| --- | :---: | --- |")
    for k in report.kill_switches:
        lines.append(f"| {k['name']} | {'**TRIPPED**' if k['triggered'] else 'ok'} | {k['reason']} |")
    lines.append("")

    if report.penalties is not None:
        pen = report.penalties
        lines.append(f"## Trade-off degradation vs. baseline\n")
        lines.append(f"Aggregate penalty **{pen['total_penalty']:.2f}** "
                     f"(reject threshold {pen['reject_threshold']:.2f}); "
                     f"headline CAGR delta {pen['headline_delta']*100:+.1f}%.\n")
        lines.append("| pillar | baseline | new | degradation | note |")
        lines.append("| --- | ---: | ---: | ---: | --- |")
        for p in pen["pillars"]:
            amp = " _(amplified)_" if p["amplified"] else ""
            lines.append(f"| {p['name']} | {p['baseline']:.3f} | {p['new']:.3f} | "
                         f"{p['degradation']:.2f} | {p['note']}{amp} |")
        lines.append("")

    lines.append("## Verdict rationale\n")
    for r in report.reasons:
        lines.append(f"- {r}")
    lines.append("")
    lines.append("---")
    lines.append("_MOFP is a research/educational fitness supervisor; it judges "
                 "multi-dimensional viability, not future returns._")
    return "\n".join(lines)


def write_workspace(report: FitnessReport, runs_dir: str) -> dict:
    """Write the three tiers + manifest into a fresh ``runs/<id>/`` and register it."""
    from ..artifacts import RunWorkspace

    ws = RunWorkspace(runs_dir, mode="mofp")

    machine = ws.machine("mofp.json")
    machine.write_text(json.dumps(report.to_dict(), indent=2, default=str), encoding="utf-8")

    agent = ws.agent("mofp_summary.json")
    agent.write_text(json.dumps(report.summary(), indent=2, default=str), encoding="utf-8")

    human = ws.human("mofp_report.md")
    human.write_text(render_markdown(report), encoding="utf-8")

    artifacts = {
        "machine": {"mofp": ws.relpath(machine)},
        "agent": {"summary": ws.relpath(agent)},
        "human": {"report": ws.relpath(human)},
    }
    manifest = {
        "run_id": ws.run_id,
        "mode": "mofp",
        "kind": "mofp",
        "created": report.created,
        "status": report.status,
        "score": report.score,
        "grade": report.grade,
        "context": report.context,
        "artifacts": artifacts,
    }
    ws.write_manifest(manifest)
    ws.register({
        "kind": "mofp",
        "status": report.status,
        "score": report.score,
        "grade": report.grade,
    })
    log.info("mofp workspace written to %s", ws.root)
    return {"root": str(ws.root), "artifacts": artifacts, "run_id": ws.run_id}
