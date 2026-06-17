"""Finalize a finished backtest into the three-tier run workspace.

The workspace is created *before* the run so the streaming ledger can write into
``machine/ledger.jsonl`` live.  After the run completes, ``finalize_backtest``
materializes the rest: raw CSVs (machine), the compressed ``summary.json``
(agent), and ``report.md`` + ``dashboard.html`` (human), then seals the run with
``manifest.json`` and registers it in the discovery index.
"""
from __future__ import annotations

import dataclasses
import json
import logging

import pandas as pd

from .dashboard import build_dashboard_html
from .summary import build_agent_summary
from .workspace import RunWorkspace

log = logging.getLogger(__name__)


def finalize_backtest(
    workspace: RunWorkspace,
    result,
    cfg,
    *,
    symbols: list[str],
    timeframe: str,
    strategies: list[str],
    ledger_path,
    include_monte_carlo: bool = True,
) -> dict:
    """Write all three tiers + manifest for a completed backtest.

    Returns the manifest dict (also written to ``manifest.json``).
    """
    # ── machine tier: raw, immutable data for ML pipelines ──
    trades_path = workspace.machine("trades.csv")
    equity_path = workspace.machine("equity.csv")
    result.equity.to_csv(equity_path)
    if result.trades:
        pd.DataFrame([t.to_dict() for t in result.trades]).to_csv(trades_path, index=False)

    ledger_path = ledger_path if (ledger_path and ledger_path.exists()) else None

    artifacts = {
        "machine": {"equity": workspace.relpath(equity_path)},
        "agent": {},
        "human": {},
    }
    if result.trades:
        artifacts["machine"]["trades"] = workspace.relpath(trades_path)
    if ledger_path:
        artifacts["machine"]["ledger"] = workspace.relpath(ledger_path)

    # ── agent + human tiers (need trades to analyze) ──
    analyzer = None
    if result.trades:
        from ..backtest.analyzer import BacktestAnalyzer
        analyzer = BacktestAnalyzer(trades_path, equity_path, ledger_path,
                                   run_id=workspace.run_id)

        summary = build_agent_summary(
            analyzer, run_id=workspace.run_id, mode=workspace.mode,
            include_monte_carlo=include_monte_carlo,
        )
        summary_path = workspace.agent("summary.json")
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        artifacts["agent"]["summary"] = workspace.relpath(summary_path)

        report_path = workspace.human("report.md")
        report_path.write_text(
            analyzer.generate_report(include_monte_carlo=include_monte_carlo),
            encoding="utf-8",
        )
        artifacts["human"]["report"] = workspace.relpath(report_path)

        dash_path = workspace.human("dashboard.html")
        dash_path.write_text(
            build_dashboard_html(analyzer, run_id=workspace.run_id, mode=workspace.mode),
            encoding="utf-8",
        )
        artifacts["human"]["dashboard"] = workspace.relpath(dash_path)
    else:
        log.warning("run %s produced no trades; agent/human tiers skipped", workspace.run_id)

    # ── manifest + discovery index ──
    eq = result.equity
    manifest = {
        "run_id": workspace.run_id,
        "mode": workspace.mode,
        "engine_version": _engine_version(),
        "universe": {"symbols": list(symbols), "n_symbols": len(symbols),
                     "timeframe": timeframe},
        "strategies": list(strategies),
        "period": {
            "start": str(eq.index[0])[:19] if len(eq) else None,
            "end": str(eq.index[-1])[:19] if len(eq) else None,
            "bars": int(len(eq)),
        },
        "signals": {"total": result.signals_total, "dropped": result.signals_dropped},
        "metrics": _jsonable(result.metrics),
        "config": dataclasses.asdict(cfg),
        "artifacts": artifacts,
        "trades": len(result.trades),
    }
    workspace.write_manifest(manifest)

    workspace.register({
        "trades": len(result.trades),
        "total_return": _jsonable(result.metrics.get("total_return")),
        "sharpe": _jsonable(result.metrics.get("sharpe")),
        "max_drawdown": _jsonable(result.metrics.get("max_drawdown")),
        "symbols": len(symbols),
        "timeframe": timeframe,
    })
    return manifest


def _engine_version() -> str:
    try:
        from .. import __version__
        return __version__
    except Exception:
        return "unknown"


def _jsonable(v):
    """Coerce numpy / non-finite scalars to plain JSON-safe Python."""
    import math
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    if not math.isfinite(f):
        return None
    return int(v) if isinstance(v, (int,)) else f
