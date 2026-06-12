"""Performance metrics computed from an equity curve and a trade list."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd


def max_drawdown(equity: pd.Series) -> float:
    if len(equity) == 0:
        return 0.0
    dd = equity / equity.cummax() - 1.0
    return float(dd.min())


def compute_metrics(equity: pd.Series, trades: list, bars_per_year: float) -> dict:
    out: dict = {}
    n = len(equity)
    first = float(equity.iloc[0]) if n else 0.0
    last = float(equity.iloc[-1]) if n else 0.0

    out["bars"] = n
    out["initial_equity"] = first
    out["final_equity"] = last
    out["total_return"] = last / first - 1.0 if first > 0 else float("nan")

    if first > 0 and last > 0 and n > 1:
        out["cagr"] = (last / first) ** (bars_per_year / n) - 1.0
    elif last <= 0:
        out["cagr"] = -1.0
    else:
        out["cagr"] = float("nan")

    rets = equity.pct_change().fillna(0.0)
    std = float(rets.std(ddof=0))
    out["sharpe"] = float(rets.mean()) / std * math.sqrt(bars_per_year) if std > 0 else 0.0
    downside = rets[rets < 0]
    dstd = float(downside.std(ddof=0)) if len(downside) else 0.0
    out["sortino"] = float(rets.mean()) / dstd * math.sqrt(bars_per_year) if dstd > 0 else 0.0
    out["max_drawdown"] = max_drawdown(equity)
    mdd = out["max_drawdown"]
    cagr = out["cagr"]
    out["calmar"] = cagr / abs(mdd) if mdd < 0 and math.isfinite(cagr) else 0.0
    out["volatility_ann"] = std * math.sqrt(bars_per_year)

    out["trades"] = len(trades)
    if trades:
        pnls = np.array([t.pnl for t in trades], dtype=float)
        rs = np.array([t.r_multiple for t in trades], dtype=float)
        wins = pnls[pnls > 0]
        losses = pnls[pnls <= 0]
        out["win_rate"] = float(len(wins)) / len(trades)
        gross_win = float(wins.sum())
        gross_loss = float(-losses.sum())
        out["profit_factor"] = gross_win / gross_loss if gross_loss > 0 else float("inf")
        out["avg_r"] = float(rs.mean())
        out["expectancy_r"] = float(rs.mean())
        out["best_r"] = float(rs.max())
        out["worst_r"] = float(rs.min())
        out["avg_win"] = float(wins.mean()) if len(wins) else 0.0
        out["avg_loss"] = float(losses.mean()) if len(losses) else 0.0
        out["total_fees"] = float(sum(t.fees for t in trades))
        held = [t.bars_held for t in trades if t.bars_held is not None]
        out["avg_bars_held"] = float(np.mean(held)) if held else float("nan")
    else:
        out.update({
            "win_rate": 0.0, "profit_factor": 0.0, "avg_r": 0.0, "expectancy_r": 0.0,
            "best_r": 0.0, "worst_r": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
            "total_fees": 0.0, "avg_bars_held": float("nan"),
        })
    return out
