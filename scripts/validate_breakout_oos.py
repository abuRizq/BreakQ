"""Full out-of-sample robustness validation of the BREAKOUT profile over the
complete 2023-05 -> 2026-06 history (~7000 bars). This is the true-OOS gate the
original validation lacked: finer calendar slices spanning BOTH regimes,
drop-best-symbol, and by-direction. A real edge clears every independent slice.

Usage: python scripts/validate_breakout_oos.py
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
pd.set_option("display.width", 200)
FETCH = 7000
W_BO = {"trend": 0.20, "momentum": 0.15, "volume": 0.25, "quality": 0.0,
        "structure": 0.40, "rs": 0.0, "news": 0.0}


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=FETCH)
            for sym in cfg.scan.symbols}


def breakout_cfg():
    c = load_config("config/backtest-fundamentals.yaml")
    c.strategies["breakout"]["enabled"] = True
    c.strategies["breakout"]["max_width_atr"] = 3.5
    c.strategies["breakout"]["vol_z_min"] = 1.5
    c.strategies["momentum"]["enabled"] = False
    c.strategies["squeeze"]["enabled"] = False
    c.score_weights.update(W_BO)
    return c


def build(c):
    return [REGISTRY[n](p) for n, p in c.strategies.items() if (p or {}).get("enabled", True)]


def date_slice(data, lo=None, hi=None):
    out = {}
    for sym, df in data.items():
        idx = pd.to_datetime(df.index, utc=True)
        m = pd.Series(True, index=df.index)
        if lo is not None:
            m &= idx >= pd.Timestamp(lo, tz="UTC")
        if hi is not None:
            m &= idx < pd.Timestamp(hi, tz="UTC")
        out[sym] = df[m.values].copy()
    return out


def run(c, data):
    return Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter()).run(
        copy.deepcopy(data), c.scan.timeframe)


def pf(d):
    l = -d.loc[d.pnl <= 0, "pnl"].sum()
    return round(d.loc[d.pnl > 0, "pnl"].sum() / l, 2) if l > 0 else float("inf")


def main():
    c = breakout_cfg()
    data = load_data(c)

    print("=== calendar half-year slices (full 2023-2026 history) ===")
    windows = [
        ("2023H2", "2023-05-01", "2024-01-01"),
        ("2024H1", "2024-01-01", "2024-07-01"),
        ("2024H2", "2024-07-01", "2025-01-01"),
        ("2025H1", "2025-01-01", "2025-07-01"),
        ("2025H2", "2025-07-01", "2026-01-01"),
        ("2026H1", "2026-01-01", "2026-07-01"),
        ("FULL", None, None),
    ]
    rows = []
    for lab, lo, hi in windows:
        m = run(c, date_slice(data, lo, hi)).metrics
        rows.append({"slice": lab, "trades": m["trades"], "pf": round(m["profit_factor"], 2),
                     "sharpe": round(m["sharpe"], 2), "ret%": round(m["total_return"] * 100, 1),
                     "maxdd%": round(m["max_drawdown"] * 100, 1), "win%": round(m["win_rate"] * 100, 1)})
    print(pd.DataFrame(rows).to_string(index=False))

    res = run(c, data)
    t = pd.DataFrame([tr.to_dict() for tr in res.trades])

    print("\n=== by direction (full) ===")
    g = t.groupby("direction")
    print(pd.DataFrame({"n": g.size(), "pf": g.apply(pf, include_groups=False),
                        "pnl": g.pnl.sum().round(0)}).to_string())

    print("\n=== by symbol (full) ===")
    g = t.groupby("symbol")
    bs = pd.DataFrame({"n": g.size(), "pf": g.apply(pf, include_groups=False),
                       "pnl": g.pnl.sum().round(0)}).sort_values("pnl")
    print(bs.to_string())
    best = bs.index[-1]
    sub = t[t.symbol != best]
    print(f"\ndrop best symbol ({best}): PF {pf(sub)} on {len(sub)} trades")

    t["y"] = pd.to_datetime(t.exit_ts, format="ISO8601", utc=True).dt.year
    g = t.groupby("y")
    print("\n=== by year ===")
    print(pd.DataFrame({"n": g.size(), "pf": g.apply(pf, include_groups=False),
                        "pnl": g.pnl.sum().round(0)}).to_string())


if __name__ == "__main__":
    main()
