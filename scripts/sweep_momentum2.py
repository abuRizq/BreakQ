"""Round-2 momentum refinement around the round-1 winner (max_stack 1.5,
adx_min 25, max_adx 40, structure-weighted), plus weight-sensitivity and a
time-slice robustness gate on the top candidates. Selection is on the WORST
slice, never peak full-period PF.

Usage: python scripts/sweep_momentum2.py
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
pd.set_option("display.width", 220)
pd.set_option("display.max_columns", 30)

CONFIG = "config/backtest-fundamentals.yaml"
W_MOM = {"trend": 0.0, "momentum": 0.15, "volume": 0.20, "quality": 0.0,
         "structure": 0.55, "rs": 0.0, "news": 0.0}
W_DEFAULT = {"trend": 0.20, "momentum": 0.15, "volume": 0.25, "quality": 0.0,
             "structure": 0.40, "rs": 0.0, "news": 0.0}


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


def make(*, max_stack=1.5, max_adx=40, adx_min=25, pullback_atr=None,
         pullback_window=None, stop=None, trail=None, targets=None,
         min_score=None, weights=None):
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
        if min_score is not None:
            c.risk.min_score = min_score
        c.score_weights.update(weights if weights is not None else W_MOM)
    return f


def run(data, fn):
    cfg = load_config(CONFIG)
    fn(cfg)
    bt = Backtester(build_strategies(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe).metrics


def row(name, m):
    return {"variant": name, "trades": m["trades"], "pf": round(m["profit_factor"], 3),
            "sharpe": round(m["sharpe"], 3), "ret": round(m["total_return"] * 100, 1),
            "maxdd": round(m["max_drawdown"] * 100, 1), "win": round(m["win_rate"] * 100, 1),
            "avg_r": round(m["avg_r"], 3)}


def main():
    cfg0 = load_config(CONFIG)
    data = load_data(cfg0)

    variants = {
        "win(s1.5_a25-40)": make(),
        # neighborhood: adx_min
        "adxmin22": make(adx_min=22),
        "adxmin28": make(adx_min=28),
        "adxmin20": make(adx_min=20),
        # neighborhood: max_adx
        "cap38": make(max_adx=38),
        "cap42": make(max_adx=42),
        "cap45": make(max_adx=45),
        # neighborhood: max_stack
        "stk1.3": make(max_stack=1.3),
        "stk1.7": make(max_stack=1.7),
        "stk2.0": make(max_stack=2.0),
        # weight sensitivity (is the edge from filters or weights?)
        "Wdefault": make(weights=W_DEFAULT),
        "Wstruct70": make(weights={**W_MOM, "structure": 0.70, "momentum": 0.10, "volume": 0.20}),
        # min_score sensitivity (edge should not hinge on score threshold)
        "ms50": make(min_score=50),
        "ms60": make(min_score=60),
        "ms65": make(min_score=65),
        # pullback quality
        "pb0.4": make(pullback_atr=0.4),
        "pb0.6": make(pullback_atr=0.6),
        # exits
        "stop3": make(stop=3.0),
        "trail3": make(trail=3.0),
        "tgt246": make(targets=[2, 4, 6]),
    }

    rows = [row(n, run(data, fn)) for n, fn in variants.items()]
    df = pd.DataFrame(rows).sort_values("pf", ascending=False)
    print("=== round-2 full-period ===")
    print(df.to_string(index=False))

    # robustness gate on the strongest candidates: worst time slice must still
    # clear the targets. Select on the worst slice, not the peak.
    cands = ["win(s1.5_a25-40)", "stk1.3", "cap42", "adxmin22", "Wstruct70", "cap45"]
    print("\n=== time-slice robustness (PF / Sharpe per slice) ===")
    slices = [("H1", 0, .5), ("H2", .5, 1), ("T1", 0, .34), ("T2", .33, .67), ("T3", .66, 1)]
    out = []
    for name in cands:
        fn = variants[name]
        rec = {"variant": name}
        worst_pf, worst_sh = 99.0, 99.0
        for lab, lo, hi in slices:
            m = run(slice_data(data, lo, hi), fn)
            rec[f"{lab}_pf"] = round(m["profit_factor"], 2)
            rec[f"{lab}_sh"] = round(m["sharpe"], 2)
            worst_pf = min(worst_pf, m["profit_factor"])
            worst_sh = min(worst_sh, m["sharpe"])
        rec["worstPF"] = round(worst_pf, 2)
        rec["worstSH"] = round(worst_sh, 2)
        out.append(rec)
    rob = pd.DataFrame(out).sort_values("worstPF", ascending=False)
    print(rob.to_string(index=False))


if __name__ == "__main__":
    main()
