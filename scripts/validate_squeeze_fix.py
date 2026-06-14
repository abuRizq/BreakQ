"""Validate the squeeze fix and decide its production placement.

Three questions:
  1. STANDALONE: does tuned squeeze (mom_atr_min=0.4, ci 40-50) clear the
     targets, and how robust is the choppiness band (neighbour bands)?
  2. PLACEMENT: is tuned squeeze accretive as a 3rd leg on the production combo
     (breakout + regime-momentum), or does it dilute it? The combo has ~700
     trades, so its worst-period Sharpe is statistically meaningful (unlike the
     thin standalone). This is the honest go/no-go for shipping squeeze.
  3. CONTRIBUTION: per-strategy trade stats inside the 3-way combo.

Selection rule (anti-overfit): clear PF>1.5 / SH>1.0 on the WORST of the two
independent regimes (P1 2019..2025-01, P2 2025-01..now). The combo is the
ground-truth deliverable.

Usage: python scripts/validate_squeeze_fix.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.ledger.writer import NullLedgerWriter

from validate_regime_system import build, cfgfor, slice_data

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 320)

DEEP_START = pd.Timestamp("2019-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")
PERIODS = {
    "MODERN 23-25":  ("2023-05-01", "2025-01-29"),
    "BEAR 21-23":    ("2021-05-01", "2023-01-29"),
    "PREVBULL 19-21": ("2019-05-01", "2021-01-29"),
}

# production squeeze gates (ci_min 40->39 by scripts/sweep_squeeze_combo.py)
SQ_TUNED = dict(mom_atr_min=0.4, ci_min=39.0, ci_max=50.0)
# a TRUE no-gate baseline (config now ships WITH the gates, so we must reset them
# explicitly -- otherwise "baseline" silently re-runs the tuned config)
NO_GATES = dict(mom_atr_min=0.0, ci_min=0.0, ci_max=200.0)


def load_deep(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=20000, start=DEEP_START)
            for sym in cfg.scan.symbols}


def squeeze_only(**sq):
    c = load_config("config/backtest-fundamentals.yaml")
    c.strategies["breakout"]["enabled"] = False
    c.strategies["momentum"]["enabled"] = False
    c.strategies["squeeze"].update(enabled=True, **sq)
    return c


def combo3(**sq):
    """Production combo (breakout + regime-momentum) + tuned squeeze as a 3rd leg."""
    c = cfgfor("combo")
    c.strategies["squeeze"].update(enabled=True, **sq)
    return c


def res_of(c, data):
    bt = Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), c.scan.timeframe)


def f(m):
    if not m or not m.get("trades"):
        return dict(n=0, pf=float("nan"), sh=float("nan"), dd=float("nan"), ret=float("nan"))
    return dict(n=m["trades"], pf=round(m["profit_factor"], 2), sh=round(m["sharpe"], 2),
                dd=round(m["max_drawdown"] * 100, 1), ret=round(m["total_return"] * 100, 1))


def report(label, cfg_fn, data, p1, p2):
    full = f(res_of(cfg_fn(), data).metrics)
    m1 = f(res_of(cfg_fn(), p1).metrics)
    m2 = f(res_of(cfg_fn(), p2).metrics)
    wpf, wsh = min(m1["pf"], m2["pf"]), min(m1["sh"], m2["sh"])
    ok = "PASS" if wpf > 1.5 and wsh > 1.0 else "fail"
    print(f"\n=== {label} ===")
    print(f"  full   : n={full['n']:3d} PF={full['pf']:.2f} SH={full['sh']:.2f} "
          f"DD={full['dd']:.1f}% ret={full['ret']:+.0f}%")
    print(f"  P1 OOS : n={m1['n']:3d} PF={m1['pf']:.2f} SH={m1['sh']:.2f}")
    print(f"  P2     : n={m2['n']:3d} PF={m2['pf']:.2f} SH={m2['sh']:.2f}")
    print(f"  worst  : PF={wpf:.2f}  SH={wsh:.2f}  {ok}")
    return dict(full=full, worst=(wpf, wsh), ok=ok)


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    print("loading deep history 2019..now ...")
    data = load_deep(cfg0)
    p1, p2 = slice_data(data, hi=SPLIT), slice_data(data, lo=SPLIT)

    print("\n" + "#" * 90)
    print("# 1) STANDALONE squeeze: baseline vs tuned, + choppiness-band robustness")
    print("#" * 90)
    report("squeeze baseline (no gates)", lambda: squeeze_only(**NO_GATES), data, p1, p2)
    report("squeeze TUNED (mom0.4, ci39-50)", lambda: squeeze_only(**SQ_TUNED), data, p1, p2)
    # band robustness around the pick
    for band in [(40.0, 48.0), (42.0, 50.0), (40.0, 52.0), (38.0, 50.0)]:
        report(f"  band check mom0.4 ci{int(band[0])}-{int(band[1])}",
               lambda b=band: squeeze_only(mom_atr_min=0.4, ci_min=b[0], ci_max=b[1]),
               data, p1, p2)

    print("\n" + "#" * 90)
    print("# 2) PLACEMENT: does tuned squeeze earn a place on the production combo?")
    print("#" * 90)
    base = report("combo2  breakout + regime-momentum (PRODUCTION)",
                  lambda: cfgfor("combo"), data, p1, p2)
    three = report("combo3  + tuned squeeze (mom0.4, ci39-50)",
                   lambda: combo3(**SQ_TUNED), data, p1, p2)

    print("\n  --- accretion check (combo3 vs combo2) ---")
    print(f"    full PF  {base['full']['pf']:.2f} -> {three['full']['pf']:.2f}   "
          f"full SH  {base['full']['sh']:.2f} -> {three['full']['sh']:.2f}   "
          f"full ret {base['full']['ret']:+.0f}% -> {three['full']['ret']:+.0f}%   "
          f"DD {base['full']['dd']:.1f}% -> {three['full']['dd']:.1f}%")
    print(f"    worst PF {base['worst'][0]:.2f} -> {three['worst'][0]:.2f}   "
          f"worst SH {base['worst'][1]:.2f} -> {three['worst'][1]:.2f}")

    print("\n" + "#" * 90)
    print("# 3) per-strategy contribution inside combo3 (full deep history)")
    print("#" * 90)
    res = res_of(combo3(**SQ_TUNED), data)
    by = {}
    for t in res.trades:
        by.setdefault(t.strategy, []).append(t)
    print(f"    {'strategy':10} {'n':>4} {'win%':>6} {'avgR':>7} {'pnl':>11}")
    for strat, ts_ in sorted(by.items(), key=lambda kv: -sum(t.pnl for t in kv[1])):
        n = len(ts_)
        wr = sum(1 for t in ts_ if t.pnl > 0) / n * 100
        ar = sum(t.r_multiple for t in ts_) / n
        pnl = sum(t.pnl for t in ts_)
        print(f"    {strat:10} {n:>4} {wr:>5.1f}% {ar:>+7.2f} {pnl:>+11.0f}")


if __name__ == "__main__":
    main()
