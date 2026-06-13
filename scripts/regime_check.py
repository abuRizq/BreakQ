"""Are momentum's P1 losses regime-clustered (=> a regime gate has a mechanism)
or pervasive (=> no honest static fix)? Run the full 7000-bar history and break
PnL down by calendar quarter and by direction, so we can see whether the edge
turns on/off with an identifiable, causally-detectable regime.

Usage: python scripts/regime_check.py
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


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=FETCH)
            for sym in cfg.scan.symbols}


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def pf(d):
    l = -d.loc[d.pnl <= 0, "pnl"].sum()
    return round(d.loc[d.pnl > 0, "pnl"].sum() / l, 2) if l > 0 else float("inf")


def main():
    cfg = load_config("config/backtest-fundamentals.yaml")
    data = load_data(cfg)
    res = Backtester(build(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter()).run(
        copy.deepcopy(data), cfg.scan.timeframe)
    t = pd.DataFrame([tr.to_dict() for tr in res.trades])
    t["exit"] = pd.to_datetime(t.exit_ts, format="ISO8601", utc=True).dt.tz_localize(None)
    t["q"] = t.exit.dt.to_period("Q")

    print("=== by quarter ===")
    g = t.groupby("q")
    out = pd.DataFrame({"n": g.size(), "pf": g.apply(pf, include_groups=False),
                        "pnl": g.pnl.sum().round(0),
                        "long_pnl": t[t.direction == "long"].groupby("q").pnl.sum().round(0),
                        "short_pnl": t[t.direction == "short"].groupby("q").pnl.sum().round(0)})
    print(out.to_string())

    print("\n=== by year ===")
    t["y"] = t.exit.dt.year
    g = t.groupby("y")
    print(pd.DataFrame({"n": g.size(), "pf": g.apply(pf, include_groups=False),
                        "pnl": g.pnl.sum().round(0), "win%": (g.apply(lambda d: (d.pnl > 0).mean()*100, include_groups=False)).round(1)}).to_string())


if __name__ == "__main__":
    main()
