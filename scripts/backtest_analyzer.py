"""CLI entry point for BreakQ backtest analysis.

Usage:
    python scripts/backtest_analyzer.py <stamp>
    python scripts/backtest_analyzer.py <stamp> --ledger output/ledger/backtest_20260613.jsonl
    python scripts/backtest_analyzer.py <stamp1> <stamp2>  # comparison mode

Examples:
    python scripts/backtest_analyzer.py 20260613T145822Z
    python scripts/backtest_analyzer.py 20260613T145822Z --ledger output/ledger/backtest_20260613.jsonl
    python scripts/backtest_analyzer.py 20260613T145822Z 20260613T145856Z --compare
"""
from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

# Fix Windows console encoding for emoji output
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# Allow running from the project root without installing the package
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from breakq.application.backtest.analyzer import BacktestAnalyzer


def resolve_paths(run_id: str, runs_dir: str = "runs", output_dir: str = "output"):
    """Resolve (trades, equity, ledger) for a run id.

    Prefers the run-scoped layout ``runs/<run_id>/machine/`` (current); falls
    back to the legacy flat ``output/backtest_*_<stamp>.csv`` layout so old runs
    remain analyzable.  ``ledger`` is None when no ledger file is present.
    """
    machine = Path(runs_dir) / run_id / "machine"
    trades, equity = machine / "trades.csv", machine / "equity.csv"
    if trades.exists() and equity.exists():
        ledger = machine / "ledger.jsonl"
        return trades, equity, (ledger if ledger.exists() else None)

    # Legacy flat layout (pre-overhaul artifacts under output/).
    trades = Path(output_dir) / f"backtest_trades_{run_id}.csv"
    equity = Path(output_dir) / f"backtest_equity_{run_id}.csv"
    if trades.exists() and equity.exists():
        ledger = Path(output_dir) / "ledger" / f"backtest_{run_id[:8]}.jsonl"
        return trades, equity, (ledger if ledger.exists() else None)

    raise FileNotFoundError(
        f"no run found for {run_id!r} under {runs_dir}/<id>/machine/ or {output_dir}/"
    )


def run_single(run_id: str, ledger_path: str | None, runs_dir: str,
               output_dir: str, no_monte_carlo: bool) -> str:
    """Analyze a single backtest run and return the Markdown report."""
    trades, equity, ledger = resolve_paths(run_id, runs_dir, output_dir)
    if ledger_path:                       # explicit override wins
        ledger = Path(ledger_path)
    analyzer = BacktestAnalyzer(trades, equity, ledger, run_id=run_id)
    return analyzer.generate_report(include_monte_carlo=not no_monte_carlo)


def run_comparison(id1: str, id2: str, runs_dir: str, output_dir: str) -> str:
    """Side-by-side comparison of two backtest runs."""
    t1, e1, _ = resolve_paths(id1, runs_dir, output_dir)
    t2, e2, _ = resolve_paths(id2, runs_dir, output_dir)

    stamp1, stamp2 = id1, id2
    a1 = BacktestAnalyzer(t1, e1, run_id=id1)
    a2 = BacktestAnalyzer(t2, e2, run_id=id2)

    s1 = a1.equity_summary()
    s2 = a2.equity_summary()

    lines = [
        f"# 📊 Backtest Comparison — `{stamp1}` vs `{stamp2}`\n",
        "## Side-by-Side Metrics\n",
        "| Metric | Run A | Run B | Delta |",
        "|--------|-------|-------|-------|",
    ]

    metric_order = [
        ("Total Return", "total_return", True),
        ("CAGR", "cagr", True),
        ("Sharpe", "sharpe", True),
        ("Sortino", "sortino", True),
        # max_drawdown is <= 0; a *higher* (less negative) value is better, so a
        # shallower drawdown in run B correctly shows green.
        ("Max Drawdown", "max_drawdown", True),
        ("Calmar", "calmar", True),
        ("Profit Factor", "profit_factor", True),
        ("Win Rate", "win_rate", True),
        ("Avg R", "avg_r", True),
        ("Trades", "trades", None),
        ("Total Fees", "total_fees", False),
        ("Exposure", "exposure", True),
    ]

    import math

    for label, key, better_higher in metric_order:
        v1 = s1.get(key, 0.0)
        v2 = s2.get(key, 0.0)
        delta = v2 - v1

        is_pct = key in {"total_return", "cagr", "max_drawdown", "win_rate", "exposure"}

        if is_pct:
            v1_s = f"{v1 * 100:+.2f}%"
            v2_s = f"{v2 * 100:+.2f}%"
            d_s = f"{delta * 100:+.2f}pp"
        elif key == "trades":
            v1_s = str(int(v1))
            v2_s = str(int(v2))
            d_s = f"{int(delta):+d}"
        elif key == "total_fees":
            v1_s = f"${v1:,.2f}"
            v2_s = f"${v2:,.2f}"
            d_s = f"${delta:+,.2f}"
        else:
            v1_s = f"{v1:.3f}"
            v2_s = f"{v2:.3f}"
            d_s = f"{delta:+.3f}"

        if better_higher is not None and math.isfinite(delta) and delta != 0:
            improved = (delta > 0) == better_higher
            icon = "🟢" if improved else "🔴"
        else:
            icon = ""

        lines.append(f"| {label} | {v1_s} | {v2_s} | {icon} {d_s} |")

    lines.append("")

    # Strategy comparison
    lines.append("## Per-Strategy Comparison\n")
    strat1 = a1.by_strategy().set_index("strategy")
    strat2 = a2.by_strategy().set_index("strategy")
    all_strats = sorted(set(strat1.index) | set(strat2.index))

    lines.append("| Strategy | A Trades | A PF | A Avg R | B Trades | B PF | B Avg R |")
    lines.append("|----------|----------|------|---------|----------|------|---------|")
    for strat in all_strats:
        r1 = strat1.loc[strat] if strat in strat1.index else None
        r2 = strat2.loc[strat] if strat in strat2.index else None
        a_t = str(int(r1["trades"])) if r1 is not None else "—"
        a_pf = f"{r1['pf']:.2f}" if r1 is not None else "—"
        a_r = f"{r1['avg_r']:+.2f}" if r1 is not None else "—"
        b_t = str(int(r2["trades"])) if r2 is not None else "—"
        b_pf = f"{r2['pf']:.2f}" if r2 is not None else "—"
        b_r = f"{r2['avg_r']:+.2f}" if r2 is not None else "—"
        lines.append(f"| {strat} | {a_t} | {a_pf} | {a_r} | {b_t} | {b_pf} | {b_r} |")

    lines.append("")
    lines.append("---\n")
    lines.append(f"*BreakQ Backtest Comparison • A=`{stamp1}` B=`{stamp2}`*\n")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        prog="backtest_analyzer",
        description="Comprehensive analysis of BreakQ backtest results.",
    )
    parser.add_argument(
        "stamps", nargs="+",
        help="Run id(s), e.g. 20260613T145822Z. "
             "One = single analysis, two = comparison.",
    )
    parser.add_argument(
        "--ledger", default=None,
        help="Override the JSONL ledger path (else auto from the run's machine tier).",
    )
    parser.add_argument(
        "--runs-dir", default="runs",
        help="Run workspace root containing <run_id>/machine/ (default: runs/).",
    )
    parser.add_argument(
        "--output-dir", default="output",
        help="Legacy flat output dir, used as a fallback for pre-overhaul runs.",
    )
    parser.add_argument(
        "--save", default=None,
        help="Save report to this file path instead of printing to stdout.",
    )
    parser.add_argument(
        "--no-monte-carlo", action="store_true",
        help="Skip Monte Carlo simulation.",
    )

    args = parser.parse_args()

    try:
        if len(args.stamps) == 1:
            report = run_single(args.stamps[0], args.ledger, args.runs_dir,
                                args.output_dir, args.no_monte_carlo)
        elif len(args.stamps) == 2:
            report = run_comparison(args.stamps[0], args.stamps[1],
                                    args.runs_dir, args.output_dir)
        else:
            parser.error("Provide 1 stamp (single analysis) or 2 stamps (comparison).")
            return 1
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if args.save:
        Path(args.save).write_text(report, encoding="utf-8")
        print(f"Report saved to {args.save}")
    else:
        print(report)

    return 0


if __name__ == "__main__":
    sys.exit(main())
