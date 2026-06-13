"""Full-portfolio validation of the regime-gated system.

Compares three profiles through the real event-driven backtester (frictions,
position limits, sizing) across the full history, both independent regimes
(P1 2023-05..2025-01, P2 2025-01..2026-06), and each calendar year:

  * breakout            -- the validated robust base
  * regime_momentum     -- momentum gated by the Market Regime Classifier, alone
  * combo               -- breakout base + regime-gated momentum overlay

The combo is the deliverable: momentum made effective by the regime classifier,
added on top of the robust breakout base. It must clear PF>1.5 AND Sharpe>1.0 in
BOTH regimes (worst-case selection), ideally beating breakout-alone.

Usage: python scripts/validate_regime_system.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import REGISTRY

logging.basicConfig(level=logging.WARNING)
pd.set_option("display.width", 260)

SPLIT = pd.Timestamp("2025-01-29", tz="UTC")
FETCH = 7000
W_BO = {"trend": 0.20, "momentum": 0.15, "volume": 0.25, "quality": 0.0,
        "structure": 0.40, "rs": 0.0, "news": 0.0}


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=FETCH)
            for sym in cfg.scan.symbols}


def slice_data(data, lo=None, hi=None):
    out = {}
    for sym, df in data.items():
        idx = pd.to_datetime(df.index, utc=True)
        m = pd.Series(True, index=df.index)
        if lo is not None:
            m &= idx >= lo
        if hi is not None:
            m &= idx < hi
        out[sym] = df[m.values].copy()
    return out


def cfgfor(profile):
    c = load_config("config/backtest-fundamentals.yaml")
    bo, sq, mo = c.strategies["breakout"], c.strategies["squeeze"], c.strategies["momentum"]
    sq["enabled"] = False
    bo["max_width_atr"] = 3.5
    bo["vol_z_min"] = 1.5
    # regime-gated momentum profile
    mo["adx_min"] = 20
    mo["max_adx"] = 30            # exhaustion cap (classifier enforces it)
    mo["max_stack_atr"] = 99.0    # let the regime classifier own trend quality
    mo["trend_slope_bars"] = 0
    mo["regime_gate"] = True
    mo["regime_er_min"] = 0.50    # efficiency-floor fix (raised 0.25->0.50; see diagnose_momentum.py)
    mo["regime_er_max"] = 1.01
    mo["regime_ci_max"] = 42.0
    c.score_weights.update(W_BO)
    if profile == "breakout":
        bo["enabled"], mo["enabled"] = True, False
    elif profile == "regime_momentum":
        bo["enabled"], mo["enabled"] = False, True
    elif profile == "combo":
        bo["enabled"], mo["enabled"] = True, True
    return c


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(c, data):
    bt = Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter())
    m = bt.run(copy.deepcopy(data), c.scan.timeframe).metrics
    return m


def fmt(m):
    if not m:
        return dict(n=0, PF=float("nan"), SH=float("nan"), DD=float("nan"), ret=float("nan"))
    return dict(n=m["trades"], PF=round(m["profit_factor"], 2), SH=round(m["sharpe"], 2),
                DD=round(m["max_drawdown"] * 100, 1), ret=round(m["total_return"] * 100, 1))


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    data = load_data(cfg0)
    p1, p2 = slice_data(data, hi=SPLIT), slice_data(data, lo=SPLIT)
    years = {y: slice_data(data, lo=pd.Timestamp(f"{y}-01-01", tz="UTC"),
                           hi=pd.Timestamp(f"{y+1}-01-01", tz="UTC")) for y in (2023, 2024, 2025, 2026)}

    for prof in ["breakout", "regime_momentum", "combo"]:
        c = cfgfor(prof)
        full, m1, m2 = fmt(run(c, data)), fmt(run(c, p1)), fmt(run(c, p2))
        print(f"\n=== {prof} ===")
        print(f"  full   : n={full['n']:3d} PF={full['PF']:.2f} SH={full['SH']:.2f} "
              f"DD={full['DD']:.1f}% ret={full['ret']:+.0f}%")
        print(f"  P1 OOS : n={m1['n']:3d} PF={m1['PF']:.2f} SH={m1['SH']:.2f}")
        print(f"  P2     : n={m2['n']:3d} PF={m2['PF']:.2f} SH={m2['SH']:.2f}")
        print(f"  worst  : PF={min(m1['PF'], m2['PF']):.2f}  SH={min(m1['SH'], m2['SH']):.2f}  "
              f"{'PASS' if min(m1['PF'], m2['PF']) > 1.5 and min(m1['SH'], m2['SH']) > 1.0 else 'fail'}")
        ys = []
        for y, d in years.items():
            m = fmt(run(c, d))
            ys.append(f"{y}:PF={m['PF']}/SH={m['SH']}(n={m['n']})")
        print("  years  : " + "  ".join(ys))


if __name__ == "__main__":
    main()
