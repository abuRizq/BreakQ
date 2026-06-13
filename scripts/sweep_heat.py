"""Sweep the correlation-aware heat cap on DEEP 2021-2026 history.

Selection lens (anti-overfit): cut the left-tail crash weeks and the max
drawdown WITHOUT dropping PF<1.5 / Sharpe<1.0 in either independent half, and
without surrendering total return.  We never select on full-period PF alone.

Halves:  P1 = 2021-01..2023-06 (2021 top + 2022 bear + early recovery, brutal)
         P2 = 2023-06..2026-06 (the previously validated regime)

Usage: python scripts/sweep_heat.py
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
from validate_regime_system import cfgfor, slice_data

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 280)

SPLIT = pd.Timestamp("2023-06-01", tz="UTC")


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(c, data):
    return Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter()).run(
        copy.deepcopy(data), c.scan.timeframe)


def cfg_heat(cap, lookback=30, floor=0.0):
    c = cfgfor("combo")
    c.risk.max_portfolio_heat = cap
    c.risk.corr_lookback = lookback
    c.risk.corr_floor = floor
    return c


def m6(res):
    m = res.metrics
    if not m:
        return None
    return dict(n=m["trades"], pf=m["profit_factor"], sh=m["sharpe"],
                dd=m["max_drawdown"] * 100, ret=m["total_return"] * 100)


def named_week_pnl(res):
    """Total PnL across the three named crash weeks."""
    conc = concurrency(res.trades)
    total = 0.0
    for d in NAMED:
        lo = pd.Timestamp(d, tz="UTC") - pd.Timedelta(days=3)
        hi = pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=8)
        total += conc[(conc.entry >= lo) & (conc.entry < hi)].pnl.sum()
    return total


def worst_week(res):
    conc = concurrency(res.trades)
    conc["week"] = conc["entry"].dt.tz_localize(None).dt.to_period("W")
    return conc.groupby("week").pnl.sum().min()


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    data = load_deep(cfg0)
    p1 = slice_data(data, hi=SPLIT)
    p2 = slice_data(data, lo=SPLIT)

    print(f"{'cap':>6} {'lb':>3} | {'full n':>6} {'PF':>5} {'SH':>5} {'DD%':>6} {'ret%':>6} | "
          f"{'P1 PF/SH':>11} {'P2 PF/SH':>11} | {'worstWk':>8} {'named3':>8}")
    print("-" * 104)

    grid = [(0.0, 30), (0.02, 30), (0.025, 30), (0.03, 30), (0.035, 30),
            (0.04, 30), (0.03, 20), (0.03, 45), (0.025, 45)]
    for cap, lb in grid:
        c = cfg_heat(cap, lb)
        rf = run(c, data)
        f = m6(rf)
        r1, r2 = m6(run(c, p1)), m6(run(c, p2))
        ww = worst_week(rf)
        nw = named_week_pnl(rf)
        tag = "off" if cap == 0 else f"{cap:.3f}"
        p1s = f"{r1['pf']:.2f}/{r1['sh']:.2f}" if r1 else "  n/a"
        p2s = f"{r2['pf']:.2f}/{r2['sh']:.2f}" if r2 else "  n/a"
        flag = ""
        if r1 and r2 and min(r1['pf'], r2['pf']) > 1.5 and min(r1['sh'], r2['sh']) > 1.0:
            flag = " PASS"
        print(f"{tag:>6} {lb:>3} | {f['n']:>6d} {f['pf']:>5.2f} {f['sh']:>5.2f} {f['dd']:>6.1f} "
              f"{f['ret']:>6.0f} | {p1s:>11} {p2s:>11} | {ww:>8.0f} {nw:>8.0f}{flag}")


if __name__ == "__main__":
    main()
