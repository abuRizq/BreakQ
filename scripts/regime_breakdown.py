"""Year-by-year regime breakdown for live-breakout-aggressive.yaml.

Runs the production Backtester over each of the operator's six regime windows
(cached per-window data already exists in .cache/) and reports, per window:
  - headline metrics (return, CAGR, Sharpe, Sortino, maxDD, Calmar, PF, win, trades)
  - LONG vs SHORT split (count / win / sum-pnl / avg-R)
  - exit-reason distribution (count / sum-pnl)

This is a research/diagnostic script (not part of the test suite). It exists so
config changes are deduced from per-regime evidence rather than guessed.

Usage:
  python scripts/regime_breakdown.py [--config config/live-breakout-aggressive.yaml]
                                     [--set KEY=VALUE ...]
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict

import pandas as pd

from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import CachedProvider, DataError
from breakq.shared.config import set_path
from breakq.interface.cli import make_provider, build_strategies, make_fundamentals
from breakq.application.backtest import Backtester

WINDOWS = [
    ("2020-08-11", "2021-06-15", "Good   (2020-21 recovery)"),
    ("2021-06-16", "2022-06-15", "EXPLOS (2021-22 bull->top)"),
    ("2022-06-16", "2023-06-15", "Good   (2022-23 bottom)"),
    ("2023-06-16", "2024-06-15", "Good   (2023-24 grind up)"),
    ("2024-06-16", "2025-06-15", "EXPLOS (2024-25 bull)"),
    ("2025-06-16", "2026-06-15", "LOSS   (2025-26 chop)"),
]


def fetch(cfg, start, end):
    provider = CachedProvider(make_provider(cfg.scan.provider, cfg),
                              cache_dir=cfg.paths.cache_dir)
    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts = pd.Timestamp(end, tz="UTC")
    data = {}
    for sym in cfg.scan.symbols:
        try:
            df = provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=cfg.backtest.bars * 4,
                                      start=start_ts, end=end_ts)
        except DataError:
            continue
        if len(df) <= cfg.backtest.warmup_bars + 10:
            continue
        data[sym] = df
    return data


def run_window(cfg, start, end):
    data = fetch(cfg, start, end)
    if not data:
        return None
    bt = Backtester(build_strategies(cfg), cfg, calendar="crypto",
                    fundamentals=make_fundamentals(cfg))
    res = bt.run(data, cfg.scan.timeframe)
    return res, len(data)


def summarize(res):
    m = res.metrics
    trades = res.trades
    # direction split
    dirs = defaultdict(lambda: [0, 0, 0.0, 0.0])  # n, wins, pnl, sum_r
    reasons = defaultdict(lambda: [0, 0.0])
    for t in trades:
        d = dirs[t.direction]
        d[0] += 1
        d[1] += 1 if t.pnl > 0 else 0
        d[2] += t.pnl
        d[3] += t.r_multiple
        r = reasons[t.reason]
        r[0] += 1
        r[1] += t.pnl
    return m, dirs, reasons


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/live-breakout-aggressive.yaml")
    ap.add_argument("--set", dest="sets", action="append", default=[])
    args = ap.parse_args()

    cfg = load_config(args.config)
    for kv in args.sets:
        k, v = kv.split("=", 1)
        set_path(cfg, k, v)

    print(f"\nCONFIG: {args.config}  overrides={args.sets}")
    print(f"  risk_per_trade={cfg.risk.risk_per_trade} max_heat={cfg.risk.max_portfolio_heat} "
          f"brake={cfg.risk.heat_brake_loss} min_score={cfg.risk.min_score} "
          f"stop_atr={cfg.risk.stop_atr_mult} max_pos={cfg.risk.max_open_positions}")
    bk = cfg.strategies.get("breakout", {})
    print(f"  breakout params: {bk}")

    hdr = (f"{'window':<28}{'ret%':>8}{'CAGR%':>7}{'Shrp':>6}{'Sort':>6}"
           f"{'maxDD%':>8}{'Calm':>6}{'PF':>6}{'win%':>6}{'trd':>5}{'syms':>5}")
    print("\n" + hdr)
    print("-" * len(hdr))

    rows = []
    for start, end, label in WINDOWS:
        out = run_window(cfg, start, end)
        if out is None:
            print(f"{label:<28}  (no data)")
            continue
        res, nsym = out
        m, dirs, reasons = summarize(res)
        rows.append((label, m, dirs, reasons, nsym))
        print(f"{label:<28}{m['total_return']*100:>8.1f}{m['cagr']*100:>7.1f}"
              f"{m['sharpe']:>6.2f}{m['sortino']:>6.2f}{m['max_drawdown']*100:>8.1f}"
              f"{m['calmar']:>6.2f}{m['profit_factor']:>6.2f}{m['win_rate']*100:>6.1f}"
              f"{m['trades']:>5}{nsym:>5}")

    # direction + reason detail
    print("\n=== LONG / SHORT split per window ===")
    for label, m, dirs, reasons, nsym in rows:
        print(f"\n{label}")
        for d in ("long", "short"):
            n, w, pnl, sr = dirs.get(d, [0, 0, 0.0, 0.0])
            if n:
                print(f"   {d:<6} n={n:>3}  win={w/n*100:>5.1f}%  pnl={pnl:>10.0f}  "
                      f"avgR={sr/n:>6.2f}")
        # top exit reasons by pnl impact
        rs = sorted(reasons.items(), key=lambda kv: kv[1][1])
        worst = rs[:3]
        best = rs[-3:]
        print(f"   exit-reasons (worst->best pnl): "
              + " | ".join(f"{k}:{v[0]}@{v[1]:.0f}" for k, v in worst)
              + "  ...  "
              + " | ".join(f"{k}:{v[0]}@{v[1]:.0f}" for k, v in best))


if __name__ == "__main__":
    sys.exit(main())
