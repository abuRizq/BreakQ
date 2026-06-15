"""Final honest record: load the LOCKED production config (no programmatic
param-setting) and report the combo across full deep history + the two
independent regimes + the recent window, so the squeeze redesign's worst-period
robustness is verifiable from the shipped YAML itself.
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
CONFIG = "config/backtest-fundamentals.yaml"
DEEP_START = pd.Timestamp("2019-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(cfg, data):
    bt = Backtester(build(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe)


def slice_data(data, lo=None, hi=None):
    out = {}
    for s, df in data.items():
        idx = pd.to_datetime(df.index, utc=True)
        m = pd.Series(True, index=df.index)
        if lo is not None:
            m &= idx >= lo
        if hi is not None:
            m &= idx < hi
        out[s] = df[m.values].copy()
    return out


def line(tag, res):
    m = res.metrics
    sq = sum(1 for t in res.trades if t.strategy == "squeeze")
    if not m or not m.get("trades"):
        print(f"  {tag:16} NO TRADES")
        return
    print(f"  {tag:16} n={m['trades']:3d}(sq={sq:2d}) PF={m['profit_factor']:.2f} "
          f"SH={m['sharpe']:.2f} DD={m['max_drawdown']*100:6.1f}% ret={m['total_return']*100:+8.1f}%")


def main():
    cfg = load_config(CONFIG)
    print(f"squeeze gates: {cfg.strategies['squeeze']}")
    print(f"squeeze floor: {cfg.risk.min_score_by_strategy}\n")
    p = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    deep = {s: p.fetch_ohlcv(s, cfg.scan.timeframe, limit=20000, start=DEEP_START) for s in cfg.scan.symbols}
    recent = {s: p.fetch_ohlcv(s, cfg.scan.timeframe, limit=cfg.backtest.bars) for s in cfg.scan.symbols}
    p1, p2 = slice_data(deep, hi=SPLIT), slice_data(deep, lo=SPLIT)

    print("PRODUCTION COMBO (locked config) -- breakout@55 + momentum@55 + squeeze@45:")
    line("full deep", run(cfg, deep))
    r1, r2 = run(cfg, p1), run(cfg, p2)
    line("P1 2019-25/01", r1)
    line("P2 25/01-now", r2)
    line("recent 3000", run(cfg, recent))
    wpf = min(r1.metrics["profit_factor"], r2.metrics["profit_factor"])
    wsh = min(r1.metrics["sharpe"], r2.metrics["sharpe"])
    print(f"\n  worst-period: PF={wpf:.2f} SH={wsh:.2f}  "
          f"{'PASS (>=1.5/>1.0)' if wpf >= 1.5 and wsh > 1.0 else 'FAIL'}")


if __name__ == "__main__":
    main()
