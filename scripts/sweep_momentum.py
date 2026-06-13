"""In-process momentum-only parameter sweep. Loads cached data once, runs many
momentum variants, prints a sorted metrics table.

Usage: python scripts/sweep_momentum.py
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
pd.set_option("display.max_columns", 30)

CONFIG = "config/backtest-fundamentals.yaml"

# momentum edge weighting from the ledger study: structure (clean pullback) is
# the edge; trend (extension) & rs are anti-predictive; quality (RSI) is messy.
W_MOM = {"trend": 0.0, "momentum": 0.15, "volume": 0.20, "quality": 0.0,
         "structure": 0.55, "rs": 0.0, "news": 0.0}


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=cfg.backtest.bars)
            for sym in cfg.scan.symbols}


def build_strategies(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run_variant(name, data, overrides) -> dict:
    cfg = load_config(CONFIG)
    overrides(cfg)
    bt = Backtester(build_strategies(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    m = bt.run(copy.deepcopy(data), cfg.scan.timeframe).metrics
    return {
        "variant": name, "trades": m["trades"], "pf": round(m["profit_factor"], 3),
        "sharpe": round(m["sharpe"], 3), "ret": round(m["total_return"] * 100, 1),
        "maxdd": round(m["max_drawdown"] * 100, 1), "win": round(m["win_rate"] * 100, 1),
        "avg_r": round(m["avg_r"], 3),
    }


def cfgfn(*, max_stack=None, max_adx=None, adx_min=None, pullback_atr=None,
          pullback_window=None, rsi_long=None, rsi_short=None,
          stop=None, trail=None, targets=None, tp1=None, trail_from_entry=None,
          min_score=None, max_pos=None, allow_short=None, weights=None):
    """Momentum-only overrides() closure."""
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
        if rsi_long is not None:
            m["rsi_long"] = rsi_long
        if rsi_short is not None:
            m["rsi_short"] = rsi_short
        if stop is not None:
            c.risk.stop_atr_mult = stop
        if trail is not None:
            c.execution.trail_atr_mult = trail
        if trail_from_entry is not None:
            c.execution.trail_from_entry = trail_from_entry
        if targets is not None:
            c.risk.target_r_multiples = tuple(targets)
        if tp1 is not None:
            c.execution.tp1_fraction = tp1
        if min_score is not None:
            c.risk.min_score = min_score
        if max_pos is not None:
            c.risk.max_open_positions = max_pos
        if allow_short is not None:
            c.risk.allow_short = allow_short
        if weights is not None:
            c.score_weights.update(weights)
    return f


def main():
    cfg0 = load_config(CONFIG)
    data = load_data(cfg0)

    variants = [
        ("baseline", cfgfn()),
        ("Wmom", cfgfn(weights=W_MOM)),
        # stack-spread cap (avoid extended/late entries)
        ("stack2.0", cfgfn(weights=W_MOM, max_stack=2.0)),
        ("stack1.5", cfgfn(weights=W_MOM, max_stack=1.5)),
        ("stack1.2", cfgfn(weights=W_MOM, max_stack=1.2)),
        ("stack1.0", cfgfn(weights=W_MOM, max_stack=1.0)),
        # adx cap (avoid exhausted trends)
        ("adxcap35", cfgfn(weights=W_MOM, max_adx=35)),
        ("adxcap30", cfgfn(weights=W_MOM, max_adx=30)),
        # both filters
        ("s1.5_a35", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35)),
        ("s1.5_a30", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=30)),
        ("s1.2_a35", cfgfn(weights=W_MOM, max_stack=1.2, max_adx=35)),
        ("s1.2_a30", cfgfn(weights=W_MOM, max_stack=1.2, max_adx=30)),
        ("s1.0_a35", cfgfn(weights=W_MOM, max_stack=1.0, max_adx=35)),
        # tighten pullback quality (shallower, must kiss the EMA)
        ("s1.5_pb0.3", cfgfn(weights=W_MOM, max_stack=1.5, pullback_atr=0.3)),
        ("s1.5_pb0.75", cfgfn(weights=W_MOM, max_stack=1.5, pullback_atr=0.75)),
        ("s1.5_pw4", cfgfn(weights=W_MOM, max_stack=1.5, pullback_window=4)),
        ("s1.5_pw8", cfgfn(weights=W_MOM, max_stack=1.5, pullback_window=8)),
        # adx_min raise (require established trend) combined with cap
        ("s1.5_adxmin25_cap40", cfgfn(weights=W_MOM, max_stack=1.5, adx_min=25, max_adx=40)),
        # exit tuning on a good base (assume s1.5_a35)
        ("X_stop3.0", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, stop=3.0)),
        ("X_stop2.0", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, stop=2.0)),
        ("X_trail3.0", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, trail=3.0)),
        ("X_trail2.0", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, trail=2.0)),
        ("X_tgt246", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, targets=[2, 4, 6])),
        ("X_tgt1_3_6", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, targets=[1, 3, 6])),
        ("X_tp0.33", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, tp1=0.33)),
        # min_score
        ("X_ms50", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, min_score=50)),
        ("X_ms60", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, min_score=60)),
        ("X_ms65", cfgfn(weights=W_MOM, max_stack=1.5, max_adx=35, min_score=65)),
    ]

    rows = [run_variant(n, data, fn) for n, fn in variants]
    df = pd.DataFrame(rows).sort_values("pf", ascending=False)
    print(df.to_string(index=False))


if __name__ == "__main__":
    main()
