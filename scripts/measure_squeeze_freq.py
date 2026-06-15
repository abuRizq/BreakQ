"""Baseline measurement for the squeeze high-frequency redesign.

Goal (CTO directive): squeeze must fire >50 trades STANDALONE in the recent
3000-bar window, while the overall production combo keeps max-DD <= -12.0% and
stays QSIM/MOFP-clean.

This script just measures the *current* state on the exact window the targets
are scored on (recent 3000 bars, the production universe/timeframe):
  * squeeze-only  : trade count + PF/SH/DD/avgR/WR
  * production combo : overall DD + per-strategy contribution

Usage: python scripts/measure_squeeze_freq.py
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
pd.set_option("display.width", 200)

CONFIG = "config/backtest-fundamentals.yaml"


def load_recent(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=cfg.backtest.bars)
            for sym in cfg.scan.symbols}


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(cfg, data):
    bt = Backtester(build(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe)


def squeeze_only(cfg):
    c = copy.deepcopy(cfg)
    c.strategies["breakout"]["enabled"] = False
    c.strategies["momentum"]["enabled"] = False
    c.strategies["squeeze"]["enabled"] = True
    return c


def m(res):
    x = res.metrics
    if not x or not x.get("trades"):
        return "  NO TRADES"
    return (f"  n={x['trades']:3d}  WR={x['win_rate']*100:5.1f}%  PF={x['profit_factor']:5.2f}  "
            f"SH={x['sharpe']:6.2f}  avgR={x['avg_r']:+5.2f}  DD={x['max_drawdown']*100:6.1f}%  "
            f"ret={x['total_return']*100:+8.1f}%")


def contrib(res):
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


def main():
    cfg = load_config(CONFIG)
    data = load_recent(cfg)
    n_bars = max(len(d) for d in data.values())
    print(f"recent window: {n_bars} bars x {len(data)} symbols ({cfg.scan.timeframe})")
    print(f"  range: {min(d.index.min() for d in data.values()).date()} .. "
          f"{max(d.index.max() for d in data.values()).date()}\n")

    print("=== SQUEEZE ONLY (standalone, recent 3000) -- TARGET >50 trades ===")
    sq = run(squeeze_only(cfg), data)
    print(m(sq))
    n_sq = sq.metrics.get("trades", 0) if sq.metrics else 0
    print(f"  >>> squeeze standalone trades = {n_sq}  ({'PASS' if n_sq > 50 else 'FAIL'} vs >50)\n")

    print("=== PRODUCTION COMBO (recent 3000) -- TARGET DD >= -12.0% ===")
    combo = run(cfg, data)
    print(m(combo))
    dd = combo.metrics.get("max_drawdown", 0) * 100 if combo.metrics else 0
    print(f"  >>> overall max-DD = {dd:.1f}%  ({'PASS' if dd >= -12.0 else 'FAIL'} vs >=-12.0%)\n")
    print("  per-strategy contribution inside the combo:")
    contrib(combo)


if __name__ == "__main__":
    main()
