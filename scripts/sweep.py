"""In-process parameter sweep: load cached data once, run many backtest variants.

Usage: python scripts/sweep.py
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

CONFIG = "config/backtest-fundamentals.yaml"


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    data = {}
    for sym in cfg.scan.symbols:
        df = provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=cfg.backtest.bars)
        data[sym] = df
    return data


def build_strategies(cfg):
    out = []
    for name, params in cfg.strategies.items():
        if not (params or {}).get("enabled", True):
            continue
        out.append(REGISTRY[name](params))
    return out


def run_variant(name: str, data, overrides) -> dict:
    cfg = load_config(CONFIG)
    overrides(cfg)
    strategies = build_strategies(cfg)
    bt = Backtester(strategies, cfg, calendar="crypto", ledger=NullLedgerWriter())
    res = bt.run(copy.deepcopy(data), cfg.scan.timeframe)
    m = res.metrics
    return {
        "variant": name, "trades": m["trades"], "pf": round(m["profit_factor"], 3),
        "sharpe": round(m["sharpe"], 3), "ret": round(m["total_return"] * 100, 1),
        "maxdd": round(m["max_drawdown"] * 100, 1), "win": round(m["win_rate"] * 100, 1),
        "avg_r": round(m["avg_r"], 3), "fees": round(m["total_fees"], 0),
    }


def cfgfn(*, momentum=True, squeeze=True, breakout=True,
          stop=None, trail=None, trail_from_entry=None, targets=None, tp1=None,
          min_score=None, risk=None, max_pos=None,
          bo_width=None, bo_volz=None, bo_adx=None,
          weights=None):
    """Build an overrides() closure from keyword knobs."""
    def f(c):
        if not momentum:
            c.strategies["momentum"]["enabled"] = False
        if not squeeze:
            c.strategies["squeeze"]["enabled"] = False
        if not breakout:
            c.strategies["breakout"]["enabled"] = False
        if bo_width is not None:
            c.strategies["breakout"]["max_width_atr"] = bo_width
        if bo_volz is not None:
            c.strategies["breakout"]["vol_z_min"] = bo_volz
        if bo_adx is not None:
            c.strategies["breakout"]["adx_min"] = bo_adx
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
        if risk is not None:
            c.risk.risk_per_trade = risk
        if max_pos is not None:
            c.risk.max_open_positions = max_pos
        if weights is not None:
            c.score_weights.update(weights)
    return f


def main():
    cfg0 = load_config(CONFIG)
    data = load_data(cfg0)

    # round-2 winner as base: breakout-only, stop 2.5, trail 2.5
    B = dict(momentum=False, squeeze=False, stop=2.5, trail=2.5)
    # fixed-weight scheme: structure is the real edge; quality & rs were
    # anti-predictive in the ledger analysis -> zero them out.
    W = {"trend": 0.20, "momentum": 0.15, "volume": 0.25, "quality": 0.0,
         "structure": 0.40, "rs": 0.0, "news": 0.0}

    variants = [
        ("base_w4_v1.5", cfgfn(**B, bo_width=4.0, bo_volz=1.5)),
        # push filters tighter
        ("w3.5_v1.5", cfgfn(**B, bo_width=3.5, bo_volz=1.5)),
        ("w3.0_v1.5", cfgfn(**B, bo_width=3.0, bo_volz=1.5)),
        ("w3.5_v2.0", cfgfn(**B, bo_width=3.5, bo_volz=2.0)),
        ("w3.0_v2.0", cfgfn(**B, bo_width=3.0, bo_volz=2.0)),
        ("w3.5_v2.5", cfgfn(**B, bo_width=3.5, bo_volz=2.5)),
        # exit tuning on a solid base (w3.5_v1.5)
        ("X_trail2.0", cfgfn(**dict(B, trail=2.0), bo_width=3.5, bo_volz=1.5)),
        ("X_trail3.0", cfgfn(**dict(B, trail=3.0), bo_width=3.5, bo_volz=1.5)),
        ("X_tgt135", cfgfn(**B, bo_width=3.5, bo_volz=1.5, targets=[1, 3, 5])),
        ("X_tgt1.5_3_5", cfgfn(**B, bo_width=3.5, bo_volz=1.5, targets=[1.5, 3, 5])),
        ("X_tp1_0.33", cfgfn(**B, bo_width=3.5, bo_volz=1.5, tp1=0.33)),
        ("X_tp1_0.5_tgt246", cfgfn(**B, bo_width=3.5, bo_volz=1.5, tp1=0.5, targets=[2, 4, 6])),
        # weight fix + min_score
        ("Wfix_ms55", cfgfn(**B, bo_width=3.5, bo_volz=1.5, weights=W, min_score=55)),
        ("Wfix_ms60", cfgfn(**B, bo_width=3.5, bo_volz=1.5, weights=W, min_score=60)),
        ("Wfix_ms65", cfgfn(**B, bo_width=3.5, bo_volz=1.5, weights=W, min_score=65)),
        # adx tighten
        ("adx22", cfgfn(**B, bo_width=3.5, bo_volz=1.5, bo_adx=22)),
        ("adx25", cfgfn(**B, bo_width=3.5, bo_volz=1.5, bo_adx=25)),
    ]

    rows = [run_variant(name, data, fn) for name, fn in variants]
    df = pd.DataFrame(rows)
    df = df.sort_values("pf", ascending=False)
    print(df.to_string(index=False))


if __name__ == "__main__":
    main()
