"""Robustness audit of the production combo (breakout + regime-gated momentum):
by direction, drop-each-symbol (is one coin carrying it?), and half-year slices
(does any window collapse?). Worst-case lens, not peak full-period PF.

Usage: python scripts/robust_regime_combo.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import REGISTRY
from validate_regime_system import load_data, slice_data, cfgfor

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 260)


def run(c, data):
    strat = [REGISTRY[n](p) for n, p in c.strategies.items() if (p or {}).get("enabled", True)]
    m = Backtester(strat, c, calendar="crypto", ledger=NullLedgerWriter()).run(
        copy.deepcopy(data), c.scan.timeframe).metrics
    return m


def line(tag, m):
    if not m:
        print(f"  {tag:22s} (no trades)")
        return
    print(f"  {tag:22s} n={m['trades']:3d}  PF={m['profit_factor']:.2f}  SH={m['sharpe']:.2f}  "
          f"DD={m['max_drawdown']*100:5.1f}%  ret={m['total_return']*100:+.0f}%")


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    data = load_data(cfg0)

    print("=== full + by direction ===")
    line("combo (full)", run(cfgfor("combo"), data))
    c_long = cfgfor("combo"); c_long.risk.allow_short = False
    line("longs only", run(c_long, data))
    c_short = cfgfor("combo"); c_short.score_weights  # shorts: invert via allow_short trick not available; skip
    # by-direction via metrics is not split; approximate with long-only vs full
    print()

    print("=== drop-one-symbol (PF should stay > 1.5) ===")
    syms = list(data.keys())
    worst = (None, 99.0)
    for drop in syms:
        sub = {s: df for s, df in data.items() if s != drop}
        m = run(cfgfor("combo"), sub)
        pf = m["profit_factor"]
        if pf < worst[1]:
            worst = (drop, pf)
        print(f"  drop {drop:9s} -> PF={pf:.2f}  SH={m['sharpe']:.2f}  n={m['trades']}")
    print(f"  WORST drop-symbol PF = {worst[1]:.2f} (without {worst[0]})\n")

    print("=== half-year slices ===")
    bounds = [("2023H2", "2023-05-01", "2024-01-01"),
              ("2024H1", "2024-01-01", "2024-07-01"),
              ("2024H2", "2024-07-01", "2025-01-01"),
              ("2025H1", "2025-01-01", "2025-07-01"),
              ("2025H2", "2025-07-01", "2026-01-01"),
              ("2026H1", "2026-01-01", "2026-07-01")]
    for tag, lo, hi in bounds:
        d = slice_data(data, lo=pd.Timestamp(lo, tz="UTC"), hi=pd.Timestamp(hi, tz="UTC"))
        line(tag, run(cfgfor("combo"), d))


if __name__ == "__main__":
    main()
