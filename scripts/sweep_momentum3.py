"""Round-3 momentum: maximize the WORST time-slice (PF & Sharpe) in the
stk1.3 neighborhood. The winner must clear PF>1.5 / Sharpe>1.0 full-period AND
be as robust as possible across every slice.

Usage: python scripts/sweep_momentum3.py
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
W_MOM = {"trend": 0.0, "momentum": 0.15, "volume": 0.20, "quality": 0.0,
         "structure": 0.55, "rs": 0.0, "news": 0.0}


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


def make(*, max_stack=1.3, max_adx=40, adx_min=25, pullback_atr=None,
         pullback_window=None, stop=None, trail=None, targets=None, tp1=None,
         min_score=None):
    def f(c):
        c.strategies["breakout"]["enabled"] = False
        c.strategies["squeeze"]["enabled"] = False
        c.strategies["momentum"]["enabled"] = True
        m = c.strategies["momentum"]
        m["max_stack_atr"] = max_stack
        m["max_adx"] = max_adx
        m["adx_min"] = adx_min
        if pullback_atr is not None:
            m["pullback_atr"] = pullback_atr
        if pullback_window is not None:
            m["pullback_window"] = pullback_window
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
        c.score_weights.update(W_MOM)
    return f


def run(data, fn):
    cfg = load_config(CONFIG)
    fn(cfg)
    bt = Backtester(build_strategies(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe).metrics


SLICES = [("full", 0, 1), ("H1", 0, .5), ("H2", .5, 1),
          ("T1", 0, .34), ("T2", .33, .67), ("T3", .66, 1)]


def main():
    cfg0 = load_config(CONFIG)
    data = load_data(cfg0)

    variants = {
        "stk1.3_base": make(),
        "stk1.4": make(max_stack=1.4),
        "stk1.3_cap42": make(max_stack=1.3, max_adx=42),
        "stk1.4_cap42": make(max_stack=1.4, max_adx=42),
        "stk1.3_pb0.6": make(max_stack=1.3, pullback_atr=0.6),
        "stk1.4_pb0.6": make(max_stack=1.4, pullback_atr=0.6),
        "stk1.4_pw8": make(max_stack=1.4, pullback_window=8),
        "stk1.3_trail3": make(max_stack=1.3, trail=3.0),
        "stk1.4_trail3": make(max_stack=1.4, trail=3.0),
        "stk1.4_stop3": make(max_stack=1.4, stop=3.0),
        "stk1.4_tp33": make(max_stack=1.4, tp1=0.33),
        "stk1.4_cap42_pb0.6": make(max_stack=1.4, max_adx=42, pullback_atr=0.6),
        "stk1.4_cap42_tr3": make(max_stack=1.4, max_adx=42, trail=3.0),
    }

    rows = []
    for name, fn in variants.items():
        rec = {"variant": name}
        wpf, wsh = 99.0, 99.0
        for lab, lo, hi in SLICES:
            m = run(slice_data(data, lo, hi) if lab != "full" else data, fn)
            rec[f"{lab}PF"] = round(m["profit_factor"], 2)
            rec[f"{lab}SH"] = round(m["sharpe"], 2)
            if lab != "full":
                wpf = min(wpf, m["profit_factor"])
                wsh = min(wsh, m["sharpe"])
            if lab == "full":
                rec["n"] = m["trades"]
        rec["wPF"] = round(wpf, 2)
        rec["wSH"] = round(wsh, 2)
        rows.append(rec)

    df = pd.DataFrame(rows).sort_values(["wSH", "wPF"], ascending=False)
    cols = ["variant", "n", "fullPF", "fullSH", "wPF", "wSH",
            "H1SH", "H2SH", "T1SH", "T2SH", "T3SH"]
    print(df[cols].to_string(index=False))


if __name__ == "__main__":
    main()
