"""Is there ANY honestly-robust profile? Test breakout-only, momentum-only, and
a diversified momentum+breakout portfolio across BOTH regimes (P1 2023-05..2025-01,
P2 2025-01..2026-06). A portfolio of decorrelated edges is genuine risk
management, not overfitting -- if it clears both periods, that's a real fix.

Usage: python scripts/combo_oos.py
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

logging.basicConfig(level=logging.WARNING)
pd.set_option("display.width", 240)
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")
FETCH = 7000

W_BO = {"trend": 0.20, "momentum": 0.15, "volume": 0.25, "quality": 0.0,
        "structure": 0.40, "rs": 0.0, "news": 0.0}
W_MOM = {"trend": 0.0, "momentum": 0.15, "volume": 0.20, "quality": 0.0,
         "structure": 0.55, "rs": 0.0, "news": 0.0}
W_BAL = {"trend": 0.10, "momentum": 0.15, "volume": 0.25, "quality": 0.0,
         "structure": 0.50, "rs": 0.0, "news": 0.0}


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=FETCH)
            for sym in cfg.scan.symbols}


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def split(data, lo=None, hi=None):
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
    # momentum: honest profile (no regime-fit stack cap; modest exhaustion cap)
    mo["max_stack_atr"] = 99.0
    mo["max_adx"] = 99.0
    mo["adx_min"] = 20
    mo["trend_slope_bars"] = 0
    bo["max_width_atr"] = 3.5
    bo["vol_z_min"] = 1.5
    if profile == "breakout":
        bo["enabled"] = True
        mo["enabled"] = False
        c.score_weights.update(W_BO)
    elif profile == "momentum":
        bo["enabled"] = False
        mo["enabled"] = True
        c.score_weights.update(W_MOM)
    elif profile == "combo":
        bo["enabled"] = True
        mo["enabled"] = True
        c.score_weights.update(W_BAL)
    elif profile == "combo_long":
        bo["enabled"] = True
        mo["enabled"] = True
        c.risk.allow_short = False
        c.score_weights.update(W_BAL)
    return c


def run(c, data):
    bt = Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), c.scan.timeframe).metrics


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    data = load_data(cfg0)
    p1, p2 = split(data, hi=SPLIT), split(data, lo=SPLIT)

    rows = []
    for prof in ["breakout", "momentum", "combo", "combo_long"]:
        c = cfgfor(prof)
        mf, m1, m2 = run(c, data), run(c, p1), run(c, p2)
        rows.append({"profile": prof,
                     "fullPF": round(mf["profit_factor"], 2), "fullSH": round(mf["sharpe"], 2),
                     "fullDD": round(mf["max_drawdown"] * 100, 1),
                     "P1_n": m1["trades"], "P1PF": round(m1["profit_factor"], 2), "P1SH": round(m1["sharpe"], 2),
                     "P2_n": m2["trades"], "P2PF": round(m2["profit_factor"], 2), "P2SH": round(m2["sharpe"], 2),
                     "minPF": round(min(m1["profit_factor"], m2["profit_factor"]), 2),
                     "minSH": round(min(m1["sharpe"], m2["sharpe"]), 2)})
    df = pd.DataFrame(rows).sort_values("minSH", ascending=False)
    print(df.to_string(index=False))


if __name__ == "__main__":
    main()
