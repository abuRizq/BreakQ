"""Final validation of the correlation-aware portfolio heat governor.

Proves the deliverable for the directive "correlation crash amplifies portfolio
heat": the governor (correlation-adjusted heat cap + rolling realized-loss
circuit breaker) cuts the crash-week tail and the max drawdown WITHOUT breaking
the validated PF>1.5 / Sharpe>1.0 edge.

Two views, three controls (off / cap / cap+brake):
  * ORIGINAL window 2023-05..2026-06 (the standing OOS mandate, split 2025-01-29)
    -- must still clear PF>1.5 & SH>1.0 in BOTH regimes.
  * DEEP window 2021-01..2026-06 (includes the named crash weeks) -- the tail and
    drawdown must shrink; report the three named weeks and the worst week.

Usage: python scripts/validate_heat_system.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import REGISTRY

from diagnose_heat import load_deep, concurrency, NAMED
from validate_regime_system import load_data, slice_data, cfgfor, SPLIT

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 280)

DEEP_SPLIT = pd.Timestamp("2023-06-01", tz="UTC")

# ── production governor settings ──
HEAT_CAP = 0.03
CORR_LB = 30
BRAKE_LOSS = 0.03
BRAKE_LB = 42


def build(c):
    return [REGISTRY[n](p) for n, p in c.strategies.items() if (p or {}).get("enabled", True)]


def run(c, d):
    return Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter()).run(
        copy.deepcopy(d), c.scan.timeframe)


def cf(cap, brake):
    c = cfgfor("combo")
    c.risk.max_portfolio_heat = cap
    c.risk.corr_lookback = CORR_LB
    c.risk.heat_brake_loss = brake
    c.risk.heat_brake_lookback = BRAKE_LB
    return c


def mm(res):
    m = res.metrics
    return dict(n=m["trades"], pf=m["profit_factor"], sh=m["sharpe"],
                dd=m["max_drawdown"] * 100, ret=m["total_return"] * 100)


def named_and_worst(res):
    conc = concurrency(res.trades)
    conc["week"] = conc["entry"].dt.tz_localize(None).dt.to_period("W")
    worst = conc.groupby("week").pnl.sum().min()
    named = {}
    for d in NAMED:
        lo = pd.Timestamp(d, tz="UTC") - pd.Timedelta(days=3)
        hi = pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=8)
        named[d] = conc[(conc.entry >= lo) & (conc.entry < hi)].pnl.sum()
    return worst, named


CONTROLS = [("off", 0.0, 0.0), ("cap", HEAT_CAP, 0.0), ("cap+brake", HEAT_CAP, BRAKE_LOSS)]


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")

    print("=" * 92)
    print("ORIGINAL window 2023-05..2026-06 (standing mandate: PASS = PF>1.5 & SH>1.0 both regimes)")
    print("=" * 92)
    data = load_data(cfg0)
    p1, p2 = slice_data(data, hi=SPLIT), slice_data(data, lo=SPLIT)
    for tag, cap, brake in CONTROLS:
        c = cf(cap, brake)
        f, m1, m2 = mm(run(c, data)), mm(run(c, p1)), mm(run(c, p2))
        w, ws = min(m1["pf"], m2["pf"]), min(m1["sh"], m2["sh"])
        print(f"  {tag:10} full PF={f['pf']:.2f} SH={f['sh']:.2f} DD={f['dd']:.1f}% "
              f"ret={f['ret']:+.0f}% n={f['n']:3d} | P1 {m1['pf']:.2f}/{m1['sh']:.2f} "
              f"| P2 {m2['pf']:.2f}/{m2['sh']:.2f} | worst {w:.2f}/{ws:.2f} "
              f"{'PASS' if w > 1.5 and ws > 1.0 else 'FAIL'}")

    print("\n" + "=" * 92)
    print("DEEP window 2021-01..2026-06 (tail & drawdown protection; includes the named crash weeks)")
    print("=" * 92)
    deep = load_deep(cfg0)
    for tag, cap, brake in CONTROLS:
        c = cf(cap, brake)
        res = run(c, deep)
        f = mm(res)
        worst, named = named_and_worst(res)
        nm = "  ".join(f"{d[5:]}={v:.0f}" for d, v in named.items())
        print(f"  {tag:10} full PF={f['pf']:.2f} SH={f['sh']:.2f} DD={f['dd']:.1f}% "
              f"ret={f['ret']:+.0f}% n={f['n']:3d} | worstWk={worst:.0f} | named[{nm}]")


if __name__ == "__main__":
    main()
