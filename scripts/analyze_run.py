"""Quick metrics from a backtest trades+equity CSV pair (no engine re-run)."""
from __future__ import annotations

import math
import sys

import numpy as np
import pandas as pd


def analyze(stamp: str, bars_per_year: float = 2190.0) -> None:
    trades = pd.read_csv(f"output/backtest_trades_{stamp}.csv")
    equity = pd.read_csv(f"output/backtest_equity_{stamp}.csv")
    eq = equity["equity"] if "equity" in equity.columns else equity.iloc[:, -1]

    rets = eq.pct_change().fillna(0.0)
    std = float(rets.std(ddof=0))
    sharpe = float(rets.mean()) / std * math.sqrt(bars_per_year) if std > 0 else 0.0
    dd = float((eq / eq.cummax() - 1.0).min())

    pnls = trades["pnl"].to_numpy(dtype=float)
    wins, losses = pnls[pnls > 0], pnls[pnls <= 0]
    pf = float(wins.sum() / -losses.sum()) if losses.sum() < 0 else float("inf")

    print(f"stamp={stamp}")
    print(f"trades={len(trades)} win_rate={len(wins)/len(pnls):.3f} pf={pf:.3f}")
    print(f"sharpe={sharpe:.3f} maxdd={dd:.3%} ret={eq.iloc[-1]/eq.iloc[0]-1:.3%}")
    print("\nby strategy:")
    g = trades.groupby("strategy")["pnl"]
    summary = pd.DataFrame({
        "n": g.count(), "pnl": g.sum(),
        "pf": trades.groupby("strategy").apply(
            lambda d: d.loc[d.pnl > 0, "pnl"].sum() / max(1e-9, -d.loc[d.pnl <= 0, "pnl"].sum()),
            include_groups=False),
    })
    print(summary.round(3).to_string())
    print("\nby symbol:")
    g2 = trades.groupby("symbol")["pnl"]
    s2 = pd.DataFrame({
        "n": g2.count(), "pnl": g2.sum(),
        "pf": trades.groupby("symbol").apply(
            lambda d: d.loc[d.pnl > 0, "pnl"].sum() / max(1e-9, -d.loc[d.pnl <= 0, "pnl"].sum()),
            include_groups=False),
    })
    print(s2.round(3).to_string())
    print("\nby strategy+direction:")
    g3 = trades.groupby(["strategy", "direction"])["pnl"]
    s3 = pd.DataFrame({"n": g3.count(), "pnl": g3.sum().round(0)})
    print(s3.to_string())


if __name__ == "__main__":
    analyze(sys.argv[1] if len(sys.argv) > 1 else "20260612T181713Z")
