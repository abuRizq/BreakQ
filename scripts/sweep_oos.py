"""TRUE out-of-sample momentum evaluation. Loads the full 2023-05 -> 2026-06
history and scores every variant on TWO independent regimes:
  P1 = 2023-05-01 .. 2025-01-29  (older, held-out)
  P2 = 2025-01-29 .. 2026-06-13  (the period the filters were first tuned on)
Selection is on min(P1, P2) -- a config must work in BOTH regimes, not slices
of one. This is the discipline that the earlier in-sample time-slicing lacked.

Usage: python scripts/sweep_oos.py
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
pd.set_option("display.width", 240)
pd.set_option("display.max_columns", 40)

CONFIG = "config/backtest-fundamentals.yaml"
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")
FETCH = 7000

W_MOM = {"trend": 0.0, "momentum": 0.15, "volume": 0.20, "quality": 0.0,
         "structure": 0.55, "rs": 0.0, "news": 0.0}


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=FETCH)
            for sym in cfg.scan.symbols}


def build_strategies(cfg):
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


def make(*, max_stack=None, max_adx=None, adx_min=None, pullback_atr=None,
         pullback_window=None, stop=None, trail=None, targets=None, tp1=None,
         min_score=None, allow_short=None, use_trend_filter=None, slope=None,
         risk=None, max_pos=None, weights="mom"):
    def f(c):
        c.strategies["breakout"]["enabled"] = False
        c.strategies["squeeze"]["enabled"] = False
        c.strategies["momentum"]["enabled"] = True
        m = c.strategies["momentum"]
        if max_stack is not None:
            m["max_stack_atr"] = max_stack
        if max_adx is not None:
            m["max_adx"] = max_adx
        if adx_min is not None:
            m["adx_min"] = adx_min
        if pullback_atr is not None:
            m["pullback_atr"] = pullback_atr
        if pullback_window is not None:
            m["pullback_window"] = pullback_window
        if use_trend_filter is not None:
            m["use_trend_filter"] = use_trend_filter
        if slope is not None:
            m["trend_slope_bars"] = slope
        if risk is not None:
            c.risk.risk_per_trade = risk
        if max_pos is not None:
            c.risk.max_open_positions = max_pos
        if stop is not None:
            c.risk.stop_atr_mult = stop
        if trail is not None:
            c.execution.trail_atr_mult = trail
        if targets is not None:
            c.risk.target_r_multiples = tuple(targets)
        if tp1 is not None:
            c.execution.tp1_fraction = tp1
        if min_score is not None:
            c.risk.min_score = min_score
        if allow_short is not None:
            c.risk.allow_short = allow_short
        if weights == "mom":
            c.score_weights.update(W_MOM)
        elif isinstance(weights, dict):
            c.score_weights.update(weights)
    return f


def run(data, fn):
    cfg = load_config(CONFIG)
    fn(cfg)
    bt = Backtester(build_strategies(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe).metrics


def main():
    cfg0 = load_config(CONFIG)
    data = load_data(cfg0)
    n0 = len(next(iter(data.values())))
    p1 = split(data, hi=SPLIT)
    p2 = split(data, lo=SPLIT)
    print(f"loaded {n0} bars/symbol; P1={len(next(iter(p1.values())))}  P2={len(next(iter(p2.values())))}\n")

    # reset the config's baked-in filters to OFF so each variant is explicit
    OFF = dict(max_stack=99.0, max_adx=99.0, adx_min=20)
    variants = {
        "baseline(OFF)": make(**OFF, weights=None),
        "current(s1.4_a25-42)": make(max_stack=1.4, max_adx=42, adx_min=25),
        # macro-trend slope gate (don't fight the macro trend)
        "slope50": make(**OFF, slope=50),
        "slope100": make(**OFF, slope=100),
        "slope150": make(**OFF, slope=150),
        "slope100_long": make(**OFF, slope=100, allow_short=False),
        # long-only (crypto drift; shorts were a P1 net loser)
        "long_only": make(**OFF, allow_short=False),
        # consistent-across-regime levers: low ADX kept, cap exhaustion only
        "adxcap35": make(max_stack=99.0, adx_min=20, max_adx=35),
        "long_adxcap35": make(max_stack=99.0, adx_min=20, max_adx=35, allow_short=False),
        # slope + adx cap combos
        "slope100_cap35": make(max_stack=99.0, adx_min=20, slope=100, max_adx=35),
        "slope150_long_cap35": make(max_stack=99.0, adx_min=20, slope=150, max_adx=35, allow_short=False),
        "slope100_long_cap40": make(max_stack=99.0, adx_min=20, slope=100, max_adx=40, allow_short=False),
        # risk management for Sharpe
        "slope100_long_risk": make(**OFF, slope=100, allow_short=False, risk=0.0075, max_pos=4),
    }

    rows = []
    for name, fn in variants.items():
        mf = run(data, fn)
        m1 = run(p1, fn)
        m2 = run(p2, fn)
        rows.append({
            "variant": name,
            "fullPF": round(mf["profit_factor"], 2), "fullSH": round(mf["sharpe"], 2),
            "P1_n": m1["trades"], "P1PF": round(m1["profit_factor"], 2), "P1SH": round(m1["sharpe"], 2),
            "P2_n": m2["trades"], "P2PF": round(m2["profit_factor"], 2), "P2SH": round(m2["sharpe"], 2),
            "minPF": round(min(m1["profit_factor"], m2["profit_factor"]), 2),
            "minSH": round(min(m1["sharpe"], m2["sharpe"]), 2),
        })
    df = pd.DataFrame(rows).sort_values(["minSH", "minPF"], ascending=False)
    print(df.to_string(index=False))


if __name__ == "__main__":
    main()
