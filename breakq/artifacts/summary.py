"""Agent tier — the compressed diagnostic ``summary.json``.

This is the artifact an LLM (or any orchestration agent) reads to understand a
run.  It is deliberately *aggregated only*: no per-trade rows, no equity curve,
no raw ledger.  The whole file is a few kilobytes so it drops into a context
window without crowding out reasoning.  Everything here is derived from the
``BacktestAnalyzer`` so the Agent and Human tiers can never disagree.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any


def _r(v: Any, nd: int = 4) -> Any:
    """Round floats for compactness; pass non-finite through as None."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int,)):
        return v
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return round(f, nd) if math.isfinite(f) else None


def _group_rows(df, name_col: str, keep: int | None = None) -> list[dict]:
    if df is None or len(df) == 0:
        return []
    df = df.sort_values("net_pnl", ascending=False)
    if keep is not None:
        df = df.head(keep)
    out = []
    for _, r in df.iterrows():
        out.append({
            name_col: r[name_col],
            "trades": int(r["trades"]),
            "win_rate": _r(r["win_rate"]),
            "avg_r": _r(r["avg_r"]),
            "pf": _r(r["pf"]),
            "net_pnl": _r(r["net_pnl"], 2),
        })
    return out


def build_agent_summary(analyzer, *, run_id: str, mode: str = "backtest",
                        include_monte_carlo: bool = True) -> dict:
    """Build the compact agent-facing summary dict from a ``BacktestAnalyzer``."""
    s = analyzer.equity_summary()

    headline = {
        "total_return": _r(s["total_return"]),
        "cagr": _r(s["cagr"]),
        "sharpe": _r(s["sharpe"]),
        "sortino": _r(s["sortino"]),
        "max_drawdown": _r(s["max_drawdown"]),
        "calmar": _r(s["calmar"]),
        "profit_factor": _r(s["profit_factor"]),
        "trades": int(s["trades"]),
        "win_rate": _r(s["win_rate"]),
        "avg_r": _r(s["avg_r"]),
        "exposure": _r(s["exposure"]),
        "total_fees": _r(s["total_fees"], 2),
    }

    # A blunt, machine-readable verdict so an agent does not have to re-derive it.
    verdict = {
        "edge_robust": bool(s["sharpe"] > 1.5 and s["profit_factor"] > 1.5),
        "severe_drawdown": bool(s["max_drawdown"] < -0.20),
        "capital_idle": bool(s["exposure"] < 0.3),
    }

    drawdowns = []
    for dd in analyzer.get_drawdown_details(top_n=3):
        drawdowns.append({
            "depth": _r(dd["depth"]),
            "start": str(dd["start"])[:10] if dd["start"] is not None else None,
            "trough": str(dd["trough"])[:10] if dd["trough"] is not None else None,
            "recovery_bars": dd["recovery_bars"],
            "duration_bars": dd["duration_bars"],
        })

    syms = _group_rows(analyzer.by_symbol(), "symbol")
    rd = analyzer.r_distribution()
    r_dist = {
        "mean": _r(rd.get("mean")), "median": _r(rd.get("median")),
        "std": _r(rd.get("std")), "skewness": _r(rd.get("skewness")),
        "pct_above_2r": _r(rd.get("pct_above_2r")),
        "pct_above_3r": _r(rd.get("pct_above_3r")),
    } if rd else {}

    summary: dict = {
        "run_id": run_id,
        "mode": mode,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "period": {
            "start": str(analyzer.equity.index[0])[:10],
            "end": str(analyzer.equity.index[-1])[:10],
            "bars": int(s["bars"]),
        },
        "headline": headline,
        "verdict": verdict,
        "drawdowns_top": drawdowns,
        "by_strategy": _group_rows(analyzer.by_strategy(), "strategy"),
        "by_direction": _group_rows(analyzer.by_direction(), "direction"),
        "by_exit_reason": _group_rows(analyzer.by_exit_reason(), "reason"),
        "symbols": {"best": syms[:3], "worst": syms[-3:][::-1] if len(syms) > 3 else []},
        "r_distribution": r_dist,
        "streaks": analyzer.streak_analysis(),
    }

    if include_monte_carlo:
        mc = analyzer.monte_carlo(n_sims=1000)
        if mc:
            summary["monte_carlo"] = {
                "actual_max_dd": _r(mc["actual_max_dd"]),
                "p95_max_dd": _r(mc["p95_max_dd"]),
                "within_p95": bool(mc["actual_max_dd"] >= mc["p95_max_dd"]),
            }

    # Signal-quality (only when a ledger is attached)
    funnel = analyzer.signal_funnel()
    if funnel:
        sq: dict = {"funnel": funnel}
        svo = analyzer.score_vs_outcome()
        if svo:
            sq["score_to_r_corr"] = _r(svo["correlation"])
            sq["n_matched"] = svo["n_matched"]
        summary["signal_quality"] = sq

    summary["recommendations"] = analyzer._generate_recommendations()
    return summary
