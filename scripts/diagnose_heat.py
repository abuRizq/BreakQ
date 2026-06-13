"""Diagnose the correlation-crash portfolio-heat failure mode.

Fetches DEEP history (2021-01 -> now, covering the named crash weeks
2021-10-25, 2022-07-25, 2024-03-04) and runs the current production combo
through the real event-driven backtester.  Then quantifies, per ISO-week:

  * trades opened, win rate, net PnL  (the symptom the directive cites)
  * peak CONCURRENT open positions and peak same-direction concurrency
    (is the loss simultaneous correlated heat?)
  * realized cross-sectional correlation of the universe that week
    (is it a correlation crash?)

This tells us whether to fix concurrent heat, sequential churn, or both,
BEFORE writing any control -- measure first.

Usage: python scripts/diagnose_heat.py
"""
from __future__ import annotations

import copy
import logging

import numpy as np
import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import REGISTRY

from validate_regime_system import cfgfor

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 260)

DEEP_START = pd.Timestamp("2021-01-01", tz="UTC")
NAMED = ["2021-10-25", "2022-07-25", "2024-03-04"]


def load_deep(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    out = {}
    for sym in cfg.scan.symbols:
        df = provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=20000, start=DEEP_START)
        out[sym] = df
    return out


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(c, data):
    bt = Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), c.scan.timeframe)


def concurrency(trades):
    """Return a DataFrame indexed by trade with the # of OTHER positions open
    (and same-direction open) at the moment each trade was entered."""
    rows = []
    for t in trades:
        e = pd.Timestamp(t.entry_ts)
        n_open = 0
        n_same = 0
        for u in trades:
            if u is t:
                continue
            ue, ux = pd.Timestamp(u.entry_ts), pd.Timestamp(u.exit_ts)
            if ue <= e < ux:  # u was open when t entered
                n_open += 1
                if u.direction == t.direction:
                    n_same += 1
        rows.append((e, t.direction, n_open + 1, n_same + 1, t.pnl, t.r_multiple))
    return pd.DataFrame(rows, columns=["entry", "dir", "concurrent", "same_dir", "pnl", "r"])


def universe_corr(data, lo, hi, n=14):
    """Mean pairwise correlation of 4h returns across the universe in [lo, hi)."""
    rets = {}
    for sym, df in data.items():
        idx = pd.to_datetime(df.index, utc=True)
        m = (idx >= lo - pd.Timedelta(days=5)) & (idx < hi)
        r = pd.Series(df["close"].to_numpy()[m]).pct_change()
        rets[sym] = r.reset_index(drop=True)
    R = pd.DataFrame(rets).dropna()
    if len(R) < n:
        return float("nan")
    C = R.tail(max(n, 10)).corr().to_numpy()
    iu = np.triu_indices_from(C, k=1)
    return float(np.nanmean(C[iu]))


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    print("fetching deep history 2021-01 -> now (cached after first run)...")
    data = load_deep(cfg0)
    span = {s: (df.index.min(), df.index.max(), len(df)) for s, df in data.items()}
    print(f"  BTCUSDT: {span['BTCUSDT'][0].date()} .. {span['BTCUSDT'][1].date()} "
          f"({span['BTCUSDT'][2]} bars)")

    c = cfgfor("combo")
    res = run(c, data)
    m = res.metrics
    print(f"\n=== current combo over FULL 2021-2026 (no heat control) ===")
    print(f"  n={m['trades']}  PF={m['profit_factor']:.2f}  SH={m['sharpe']:.2f}  "
          f"DD={m['max_drawdown']*100:.1f}%  ret={m['total_return']*100:+.0f}%")

    conc = concurrency(res.trades)
    conc["week"] = conc["entry"].dt.to_period("W").apply(lambda p: p.start_time.date())

    print("\n=== PnL / win-rate by concurrent-position bucket at entry ===")
    conc["cbucket"] = pd.cut(conc["concurrent"], [0, 1, 2, 3, 4, 99],
                             labels=["1", "2", "3", "4", "5+"])
    g = conc.groupby("cbucket", observed=True)
    print(pd.DataFrame({"n": g.size(),
                        "win%": (g.apply(lambda d: (d.pnl > 0).mean() * 100, include_groups=False)).round(0),
                        "avg_r": g.r.mean().round(3),
                        "pnl": g.pnl.sum().round(0)}).to_string())

    print("\n=== same-direction concurrency bucket at entry ===")
    conc["sbucket"] = pd.cut(conc["same_dir"], [0, 1, 2, 3, 99],
                             labels=["1", "2", "3", "4+"])
    g = conc.groupby("sbucket", observed=True)
    print(pd.DataFrame({"n": g.size(),
                        "win%": (g.apply(lambda d: (d.pnl > 0).mean() * 100, include_groups=False)).round(0),
                        "avg_r": g.r.mean().round(3),
                        "pnl": g.pnl.sum().round(0)}).to_string())

    print("\n=== 12 WORST weeks by net PnL (the failure mode) ===")
    wk = conc.groupby("week")
    wt = pd.DataFrame({"n": wk.size(),
                       "win%": (wk.apply(lambda d: (d.pnl > 0).mean() * 100, include_groups=False)).round(0),
                       "peak_conc": wk.concurrent.max(),
                       "peak_same": wk.same_dir.max(),
                       "pnl": wk.pnl.sum().round(0)}).sort_values("pnl")
    print(wt.head(12).to_string())

    print("\n=== the three NAMED weeks (universe correlation that week) ===")
    for d in NAMED:
        wstart = pd.Timestamp(d, tz="UTC")
        lo = wstart - pd.Timedelta(days=3)
        hi = wstart + pd.Timedelta(days=8)
        sub = conc[(conc.entry >= lo) & (conc.entry < hi)]
        rho = universe_corr(data, lo, hi)
        if len(sub):
            print(f"  {d}: n={len(sub)} win%={(sub.pnl>0).mean()*100:.0f} "
                  f"pnl={sub.pnl.sum():.0f} peak_conc={sub.concurrent.max()} "
                  f"peak_same={sub.same_dir.max()} univ_corr={rho:.2f}")
        else:
            print(f"  {d}: no trades that week  univ_corr={rho:.2f}")


if __name__ == "__main__":
    main()
