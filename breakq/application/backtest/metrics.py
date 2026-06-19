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


def compute_metrics(equity: pd.Series, trades: list, bars_per_year: float,
                    *, total_withdrawn: float = 0.0) -> dict:
    out: dict = {}
    n = len(equity)
    first = float(equity.iloc[0]) if n else 0.0
    last = float(equity.iloc[-1]) if n else 0.0

    out["bars"] = n
    out["initial_equity"] = first
    out["final_equity"] = last
    out["total_withdrawn"] = total_withdrawn

    # True wealth = final_equity + total_withdrawn (money already taken out).
    # Total Return and CAGR reflect the full income generated, not the
    # depleted account balance.  Risk metrics (Sharpe, Sortino, Max DD)
    # use the actual equity curve (which includes the withdrawals'
    # downward steps) — giving an honest view of the balance at risk.
    true_final = last + total_withdrawn
    out["true_wealth"] = true_final
    out["total_return"] = true_final / first - 1.0 if first > 0 else float("nan")

    if first > 0 and true_final > 0 and n > 1:
        out["cagr"] = (true_final / first) ** (bars_per_year / n) - 1.0
    elif true_final <= 0:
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


def drawdown_details(equity: pd.Series, top_n: int = 5) -> list[dict]:
    """Return the top-N deepest drawdown episodes with timing information.

    Each dict contains: start, trough, recovery (or None if unrecovered),
    depth (negative fraction), duration_bars, recovery_bars.
    """
    if len(equity) < 2:
        return []

    cummax = equity.cummax()
    dd = equity / cummax - 1.0

    # Find drawdown episodes by tracking peak-to-trough-to-recovery spans.
    episodes: list[dict] = []
    in_dd = False
    start_idx = None
    trough_idx = None
    trough_depth = 0.0

    for i in range(len(dd)):
        val = float(dd.iloc[i])
        if val < 0 and not in_dd:
            # Entering a drawdown
            in_dd = True
            start_idx = i - 1 if i > 0 else 0
            trough_idx = i
            trough_depth = val
        elif val < 0 and in_dd:
            if val < trough_depth:
                trough_idx = i
                trough_depth = val
        elif val >= 0 and in_dd:
            # Recovered
            episodes.append({
                "start": equity.index[start_idx],
                "trough": equity.index[trough_idx],
                "recovery": equity.index[i],
                "depth": trough_depth,
                "duration_bars": i - start_idx,
                "recovery_bars": i - trough_idx,
            })
            in_dd = False

    # Handle unrecovered drawdown at the end
    if in_dd:
        episodes.append({
            "start": equity.index[start_idx],
            "trough": equity.index[trough_idx],
            "recovery": None,
            "depth": trough_depth,
            "duration_bars": len(equity) - 1 - start_idx,
            "recovery_bars": None,
        })

    episodes.sort(key=lambda e: e["depth"])
    return episodes[:top_n]


def rolling_sharpe(equity: pd.Series, window: int, bars_per_year: float = 2190.0) -> pd.Series:
    """Compute a rolling annualized Sharpe ratio over a bar window."""
    rets = equity.pct_change().fillna(0.0)
    roll_mean = rets.rolling(window, min_periods=window).mean()
    roll_std = rets.rolling(window, min_periods=window).std(ddof=0)
    sharpe = (roll_mean / roll_std.replace(0.0, float("nan"))) * math.sqrt(bars_per_year)
    sharpe.name = "rolling_sharpe"
    return sharpe


def exposure_ratio(equity: pd.Series) -> float:
    """Fraction of bars where equity is changing (positions are open)."""
    if len(equity) < 2:
        return 0.0
    changes = equity.diff().fillna(0.0)
    active = (changes != 0.0).sum()
    return float(active) / (len(equity) - 1)
