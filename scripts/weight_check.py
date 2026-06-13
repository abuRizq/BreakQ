"""Final config: does fixing anti-predictive weights (quality/rs -> 0) help?"""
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

prov = CachedProvider(BinanceProvider(), cache_dir=".cache")
cfg0 = load_config(CONFIG)
data = {s: prov.fetch_ohlcv(s, cfg0.scan.timeframe, limit=cfg0.backtest.bars) for s in cfg0.scan.symbols}


def base(c):
    c.strategies["momentum"]["enabled"] = False
    c.strategies["squeeze"]["enabled"] = False
    c.strategies["breakout"]["max_width_atr"] = 3.5
    c.strategies["breakout"]["vol_z_min"] = 1.5
    c.risk.stop_atr_mult = 2.5
    c.execution.trail_atr_mult = 2.5
    c.risk.target_r_multiples = (1.5, 3.0, 5.0)


W = {"trend": 0.20, "momentum": 0.15, "volume": 0.25, "quality": 0.0,
     "structure": 0.40, "rs": 0.0, "news": 0.0}


def run(name, extra):
    c = load_config(CONFIG); base(c); extra(c)
    strat = [REGISTRY[n](p) for n, p in c.strategies.items() if (p or {}).get("enabled", True)]
    res = Backtester(strat, c, calendar="crypto", ledger=NullLedgerWriter()).run(copy.deepcopy(data), c.scan.timeframe)
    m = res.metrics
    return {"cfg": name, "trades": m["trades"], "pf": round(m["profit_factor"], 3),
            "sharpe": round(m["sharpe"], 3), "ret": round(m["total_return"] * 100, 1),
            "maxdd": round(m["max_drawdown"] * 100, 1)}


rows = [
    run("current_weights_ms55", lambda c: None),
    run("fixed_weights_ms55", lambda c: c.score_weights.update(W)),
    run("fixed_weights_ms60", lambda c: (c.score_weights.update(W), setattr(c.risk, "min_score", 60.0))),
    run("fixed_weights_ms50", lambda c: (c.score_weights.update(W), setattr(c.risk, "min_score", 50.0))),
]
print(pd.DataFrame(rows).to_string(index=False))
