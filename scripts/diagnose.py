"""Deep-dive diagnostics on a backtest trades CSV: what predicts outcomes?"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

stamp = sys.argv[1] if len(sys.argv) > 1 else "20260612T183352Z"
t = pd.read_csv(f"output/backtest_trades_{stamp}.csv")


def pf(d: pd.DataFrame) -> float:
    w = d.loc[d.pnl > 0, "pnl"].sum()
    l = -d.loc[d.pnl <= 0, "pnl"].sum()
    return w / l if l > 0 else float("inf")


print("=== exit reason ===")
g = t.groupby("reason")
print(pd.DataFrame({"n": g.size(), "avg_r": g.r_multiple.mean().round(3),
                    "pnl": g.pnl.sum().round(0)}).to_string())

print("\n=== score buckets (all) ===")
t["score_b"] = pd.cut(t.score, [0, 55, 60, 65, 70, 75, 101])
g = t.groupby("score_b", observed=True)
print(pd.DataFrame({"n": g.size(), "avg_r": g.r_multiple.mean().round(3),
                    "pf": g.apply(pf, include_groups=False).round(3),
                    "pnl": g.pnl.sum().round(0)}).to_string())

print("\n=== score buckets per strategy ===")
for s in t.strategy.unique():
    d = t[t.strategy == s]
    g = d.groupby("score_b", observed=True)
    print(f"\n{s}:")
    print(pd.DataFrame({"n": g.size(), "avg_r": g.r_multiple.mean().round(3),
                        "pf": g.apply(pf, include_groups=False).round(3)}).to_string())

print("\n=== strategy x direction ===")
g = t.groupby(["strategy", "direction"])
print(pd.DataFrame({"n": g.size(), "avg_r": g.r_multiple.mean().round(3),
                    "pf": g.apply(pf, include_groups=False).round(3),
                    "pnl": g.pnl.sum().round(0)}).to_string())

print("\n=== bars held buckets ===")
t["held_b"] = pd.cut(t.bars_held, [0, 3, 8, 16, 32, 1000])
g = t.groupby("held_b", observed=True)
print(pd.DataFrame({"n": g.size(), "avg_r": g.r_multiple.mean().round(3),
                    "pnl": g.pnl.sum().round(0)}).to_string())

print("\n=== monthly pnl ===")
t["month"] = pd.to_datetime(t.exit_ts, format="ISO8601", utc=True).dt.to_period("M")
g = t.groupby("month")
print(pd.DataFrame({"n": g.size(), "pnl": g.pnl.sum().round(0)}).to_string())

print("\n=== breakout long vs short by month (regime check) ===")
d = t[t.strategy == "breakout"]
piv = d.pivot_table(index="month", columns="direction", values="pnl", aggfunc="sum").round(0)
print(piv.to_string())
