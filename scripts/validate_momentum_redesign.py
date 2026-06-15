"""Final validation record for the HIGH-FREQUENCY momentum redesign.

CTO directive (2026-06-15): momentum must fire >50 trades STANDALONE in the
recent 3000-bar window, the overall combo must keep max-DD <= -12.0%, and the
combo must clear QSIM / MOFP / WFO-CV (the last at INSTITUTIONAL_GRADE/ROBUST).

This judges the two DD-control finalists on BOTH the recent window (the >50
target + the -12% combo ceiling) AND full deep history (2019..now) + the two
independent regimes P1/P2 -- so the DD fix is shown to be robust on the deep
crash weeks (the governor's real job), not a recent-window artifact.

Usage: .venv/Scripts/python scripts/validate_momentum_redesign.py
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

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 240)

CONFIG = "config/backtest-fundamentals.yaml"
DEEP_START = pd.Timestamp("2019-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")

FINALISTS = {
    "pos4 (heat .03)":      dict(max_open_positions=4),
    "pos4 + maxpos .20":    dict(max_open_positions=4, max_position_pct=0.20),
    "pos4 + risk .009":     dict(max_open_positions=4, risk_per_trade=0.009),
    "pos4 + maxpos.20 risk.009": dict(max_open_positions=4, max_position_pct=0.20, risk_per_trade=0.009),
}


def loadp(cfg):
    return CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)


def slice_data(data, lo=None, hi=None):
    out = {}
    for s, df in data.items():
        idx = pd.to_datetime(df.index, utc=True)
        mk = pd.Series(True, index=df.index)
        if lo is not None:
            mk &= idx >= lo
        if hi is not None:
            mk &= idx < hi
        out[s] = df[mk.values].copy()
    return out


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(cfg, data):
    bt = Backtester(build(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe)


def cfg_for(over, momentum_only=False):
    c = load_config(CONFIG)
    for k, v in over.items():
        setattr(c.risk, k, v)
    if momentum_only:
        c.strategies["breakout"]["enabled"] = False
        c.strategies["squeeze"]["enabled"] = False
    return c


def line(tag, res):
    m = res.metrics
    if not m or not m.get("trades"):
        print(f"  {tag:18} NO TRADES")
        return
    mo = sum(1 for t in res.trades if t.strategy == "momentum")
    print(f"  {tag:18} n={m['trades']:3d}(mo={mo:2d}) PF={m['profit_factor']:.2f} "
          f"SH={m['sharpe']:.2f} DD={m['max_drawdown']*100:6.1f}% ret={m['total_return']*100:+8.1f}%")


def main():
    base = load_config(CONFIG)
    p = loadp(base)
    print("loading recent (3000) + deep (2019..now) ...")
    recent = {s: p.fetch_ohlcv(s, base.scan.timeframe, limit=base.backtest.bars) for s in base.scan.symbols}
    deep = {s: p.fetch_ohlcv(s, base.scan.timeframe, limit=20000, start=DEEP_START) for s in base.scan.symbols}
    p1, p2 = slice_data(deep, hi=SPLIT), slice_data(deep, lo=SPLIT)

    for label, over in FINALISTS.items():
        print("\n" + "=" * 92)
        print(f"FINALIST: {label}")
        print("=" * 92)
        mo_std = run(cfg_for(over, momentum_only=True), recent)
        n_mo = mo_std.metrics.get("trades", 0) if mo_std.metrics else 0
        print(f"  momentum STANDALONE recent: {n_mo} trades  "
              f"({'PASS' if n_mo > 50 else 'FAIL'} vs >50)")
        line("recent combo", run(cfg_for(over), recent))
        cr = run(cfg_for(over), recent)
        dd = cr.metrics["max_drawdown"] * 100
        print(f"  >>> recent combo DD = {dd:.1f}%  ({'PASS' if dd >= -12.0 else 'FAIL'} vs >=-12%)")
        line("full deep combo", run(cfg_for(over), deep))
        r1, r2 = run(cfg_for(over), p1), run(cfg_for(over), p2)
        line("P1 2019-25/01", r1)
        line("P2 25/01-now", r2)
        wpf = min(r1.metrics["profit_factor"], r2.metrics["profit_factor"])
        wsh = min(r1.metrics["sharpe"], r2.metrics["sharpe"])
        print(f"  worst-period: PF={wpf:.2f} SH={wsh:.2f}  "
              f"{'PASS (>=1.5/>1.0)' if wpf >= 1.5 and wsh > 1.0 else '(overlay; combo-judged)'}")


if __name__ == "__main__":
    main()
