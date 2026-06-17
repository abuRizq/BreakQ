"""Final robustness gate on the COMMITTED config (loaded from file, no
overrides): time-slice stability, direction/symbol breakdown, concentration.
A real edge survives every slice; a curve-fit collapses on a held-out slice.
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.application.backtest import Backtester
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import BinanceProvider, CachedProvider
from breakq.infrastructure.ledger.writer import NullLedgerWriter
from breakq.domain.signals import REGISTRY

logging.basicConfig(level=logging.WARNING)
CONFIG = "config/backtest-fundamentals.yaml"


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=cfg.backtest.bars)
            for sym in cfg.scan.symbols}


def build_strategies(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def slice_data(data, lo, hi):
    out = {}
    for sym, df in data.items():
        n = len(df)
        out[sym] = df.iloc[int(n * lo):int(n * hi)].copy()
    return out


def run(data):
    cfg = load_config(CONFIG)
    bt = Backtester(build_strategies(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe)


def pf_of(trades):
    if not trades:
        return 0.0
    w = sum(t.pnl for t in trades if t.pnl > 0)
    l = -sum(t.pnl for t in trades if t.pnl <= 0)
    return round(w / l, 3) if l > 0 else float("inf")


def main():
    cfg0 = load_config(CONFIG)
    data = load_data(cfg0)

    print("=== time-slice robustness (committed config) ===")
    rows = []
    for label, lo, hi in [("full", 0, 1), ("H1", 0, .5), ("H2", .5, 1),
                          ("T1", 0, .34), ("T2", .33, .67), ("T3", .66, 1)]:
        m = run(slice_data(data, lo, hi)).metrics
        rows.append({"slice": label, "trades": m["trades"], "pf": round(m["profit_factor"], 3),
                     "sharpe": round(m["sharpe"], 3), "ret": round(m["total_return"] * 100, 1),
                     "maxdd": round(m["max_drawdown"] * 100, 1), "win": round(m["win_rate"] * 100, 1)})
    print(pd.DataFrame(rows).to_string(index=False))

    res = run(data)
    t = pd.DataFrame([tr.to_dict() for tr in res.trades])

    def pf(d):
        l = -d.loc[d.pnl <= 0, "pnl"].sum()
        return round(d.loc[d.pnl > 0, "pnl"].sum() / l, 3) if l > 0 else float("inf")

    print("\n=== by direction ===")
    g = t.groupby("direction")
    print(pd.DataFrame({"n": g.size(), "pf": g.apply(pf, include_groups=False),
                        "pnl": g.pnl.sum().round(0)}).to_string())

    print("\n=== by symbol ===")
    g = t.groupby("symbol")
    bs = pd.DataFrame({"n": g.size(), "pf": g.apply(pf, include_groups=False),
                       "pnl": g.pnl.sum().round(0)}).sort_values("pnl")
    print(bs.to_string())
    best = bs.index[-1]
    print(f"\ndrop best symbol ({best}): PF {pf(t[t.symbol != best])} on {len(t[t.symbol!=best])} trades")

    t["month"] = pd.to_datetime(t.exit_ts, format="ISO8601", utc=True).dt.tz_localize(None).dt.to_period("M")
    mp = t.groupby("month").pnl.sum()
    print(f"positive months: {(mp > 0).sum()}/{len(mp)}")


if __name__ == "__main__":
    main()
