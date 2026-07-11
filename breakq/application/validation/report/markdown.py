"""Human renderers: rich console verdict + the committee-memo markdown."""
from __future__ import annotations

from ..suites.base import FAIL, PASS, SKIP, WARN
from .model import ValidationReport

_VERDICT_STYLE = {
    "CERTIFIED": "bold green", "APPROVED": "green", "PROVISIONAL": "yellow",
    "REJECTED": "bold red", "VETOED": "bold red", "INCONCLUSIVE": "dim",
}
_GATE_STYLE = {PASS: "green", WARN: "yellow", FAIL: "red", SKIP: "dim"}


def render_console(report: ValidationReport, console) -> None:
    from rich.table import Table

    style = _VERDICT_STYLE.get(report.final_verdict, "white")
    console.print()
    console.print(f"[{style}]VALIDATION {report.final_verdict}[/{style}] "
                  f"— score {report.score:.1f}/100 (level: {report.level})")
    for cap in report.final.caps_applied:
        console.print(f"  [dim]{cap}[/dim]")

    table = Table(title=None, show_lines=False)
    table.add_column("suite")
    table.add_column("verdict")
    table.add_column("score", justify="right")
    table.add_column("headline")
    for s in report.suites:
        gate_style = _GATE_STYLE.get(s.verdict, "white")
        headline = s.reasons[0] if s.reasons else (
            "inconclusive" if s.inconclusive else "all gates pass")
        table.add_row(s.suite, f"[{gate_style}]{s.verdict}[/{gate_style}]",
                      f"{s.score:.0f}", headline[:100])
    console.print(table)

    if report.kill_switches():
        console.print(f"[bold red]kill-switches:[/bold red] "
                      f"{', '.join(report.kill_switches())}")
    b = report.budget
    if b:
        console.print(f"[dim]{b.get('backtests_run', 0)} backtests "
                      f"({b.get('cache_hits', 0)} cache hits), "
                      f"n_jobs={b.get('n_jobs', 1)}, "
                      f"{report.elapsed_s:.1f}s[/dim]")


def render_markdown(report: ValidationReport) -> str:
    lines = [
        "# Validation Report",
        "",
        f"**Verdict: {report.final_verdict}** — composite score "
        f"{report.score:.1f}/100 (level `{report.level}`, mode `{report.mode}`)",
        "",
        f"- Created: {report.created}",
        f"- Universe: {', '.join(report.context.get('symbols', []))} "
        f"@ {report.context.get('timeframe', '?')}",
        f"- Strategies: {', '.join(report.context.get('strategies', []))}",
        f"- Search breadth (DSR n_trials): {report.n_trials.get('effective')} "
        f"(declared {report.n_trials.get('declared')}, "
        f"ledger {report.n_trials.get('ledger')}, grid {report.n_trials.get('grid')})",
        f"- Cost: {report.budget.get('backtests_run', 0)} backtests, "
        f"{report.budget.get('cache_hits', 0)} cache hits, "
        f"n_jobs {report.budget.get('n_jobs', 1)}, {report.elapsed_s:.1f}s",
        "",
    ]
    for cap in report.final.caps_applied:
        lines.append(f"> **Cap applied:** {cap}")
    if report.kill_switches():
        lines.append(f"> **KILL-SWITCHES TRIPPED:** {', '.join(report.kill_switches())}")
    lines.append("")

    lines.append("## Suite verdicts")
    lines.append("")
    lines.append("| suite | verdict | score | headline |")
    lines.append("|---|---|---:|---|")
    for s in report.suites:
        headline = s.reasons[0] if s.reasons else (
            "inconclusive" if s.inconclusive else "all gates pass")
        lines.append(f"| {s.suite} | {s.verdict} | {s.score:.0f} | {headline} |")
    lines.append("")

    lines.append("## Gates")
    lines.append("")
    for s in report.suites:
        if not s.gates:
            continue
        lines.append(f"### {s.suite}")
        lines.append("")
        lines.append("| gate | verdict | value | threshold | detail |")
        lines.append("|---|---|---:|---:|---|")
        for g in s.gates:
            d = g.to_dict()
            lines.append(
                f"| {g.key} | {g.verdict} | {d['value'] if d['value'] is not None else '—'} "
                f"| {g.threshold if g.threshold is not None else '—'} | {g.message} |")
        lines.append("")
        if s.metrics:
            compact = ", ".join(
                f"{k}={v}" for k, v in list(s.metrics.items())[:10]
                if not isinstance(v, (dict, list)))
            lines.append(f"*Metrics:* {compact}")
            lines.append("")

    if report.suggestions():
        lines.append("## Suggested remedies")
        lines.append("")
        for sug in report.suggestions():
            lines.append(f"- **{sug['target']}** ({sug['direction']}, from "
                         f"{sug['reason']}): {sug['text']}")
        lines.append("")

    if report.candidates is not None:
        lines.append("## Grid candidates")
        lines.append("")
        lines.append("| rank | params | verdict | score | OOS Sharpe CI |")
        lines.append("|---:|---|---|---:|---|")
        for c in report.candidates[:20]:
            ci = c.get("oos_sharpe_ci") or ["—", "—"]
            lines.append(f"| {c.get('rank')} | `{c.get('params')}` "
                         f"| {c.get('verdict', '—')} | {c.get('score', 0):.0f} "
                         f"| [{ci[0]}, {ci[1]}] |")
        lines.append("")
        if report.search:
            lines.append(f"*Search-level statistics:* "
                         f"PBO={report.search.get('pbo')}, "
                         f"RC p={report.search.get('rc_pvalue')}, "
                         f"SPA p={report.search.get('spa_pvalue')}, "
                         f"FDR survivors={report.search.get('fdr_survivors')}")
            lines.append("")

    lines.append("## Fold reasons")
    lines.append("")
    for reason in report.final.reasons:
        lines.append(f"- {reason}")
    lines.append("")
    return "\n".join(lines)
