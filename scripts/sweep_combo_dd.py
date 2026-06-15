"""Bring the production combo DD back under -12% after the momentum redesign.

The high-frequency momentum overlay (28->53 standalone) nearly doubled momentum's
combo footprint and pushed combo DD -8.9% -> -12.9% (a portfolio INTERACTION:
more same-direction concurrency in drawdowns). The correlation-heat governor is
the designed tool for exactly this. This sweep finds the lightest DD-control
setting that restores combo DD <= -12% while:
  * keeping momentum STANDALONE > 50 (the hard target -- must not be collateral
    damage), and
  * preserving combo quality (PF/SH/ret) for the WFO-CV/QSIM/MOFP guardrails.

Reports recent-3000 combo + the deep P1/P2 worst-period for each option.

Usage: .venv/Scripts/python scripts/sweep_combo_dd.py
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

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 240)

CONFIG = "config/backtest-fundamentals.yaml"
DEEP_START = pd.Timestamp("2019-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")

# DD-control options (applied over the production risk block) --------------------
OPTS = {
    "PROD (heat.03 brake.03 pos5)": dict(),
    "pos 4":                        dict(max_open_positions=4),
    "pos4 heat.028":                dict(max_open_positions=4, max_portfolio_heat=0.028),
    "pos4 brake.027":               dict(max_open_positions=4, heat_brake_loss=0.027),
    "pos4 brake.025":               dict(max_open_positions=4, heat_brake_loss=0.025),
    "pos4 corrfloor.2":             dict(max_open_positions=4, corr_floor=0.2),
}


def load_recent(cfg):
    p = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {s: p.fetch_ohlcv(s, cfg.scan.timeframe, limit=cfg.backtest.bars) for s in cfg.scan.symbols}


def load_deep(cfg):
    p = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {s: p.fetch_ohlcv(s, cfg.scan.timeframe, limit=20000, start=DEEP_START) for s in cfg.scan.symbols}


def slice_data(data, lo=None, hi=None):
    out = {}
    for s, df in data.items():
        idx = pd.to_datetime(df.index, utc=True)
        mk = pd.Series(True, index=df.index)
        if lo is not None:
            mk &= idx >= lo
        if hi is not None:
            mk &= idx < hi
        out[s] = df[mk.values].copy()
    return out


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(cfg, data):
    bt = Backtester(build(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe)


def cfg_for(over, momentum_only=False):
    c = load_config(CONFIG)
    for k, v in over.items():
        setattr(c.risk, k, v)
    if momentum_only:
        c.strategies["breakout"]["enabled"] = False
        c.strategies["squeeze"]["enabled"] = False
    return c


def st(res):
    m = res.metrics
    if not m or not m.get("trades"):
        return dict(n=0, pf=0.0, sh=0.0, dd=0.0, ret=0.0)
    return dict(n=m["trades"], pf=round(m["profit_factor"], 2), sh=round(m["sharpe"], 2),
                dd=round(m["max_drawdown"] * 100, 1), ret=round(m["total_return"] * 100, 1))


def mo_leg(res):
    return sum(1 for t in res.trades if t.strategy == "momentum")


def main():
    cfg = load_config(CONFIG)
    print("loading recent (3000) + deep (2019..now) ...")
    recent = load_recent(cfg)
    deep = load_deep(cfg)
    p1, p2 = slice_data(deep, hi=SPLIT), slice_data(deep, lo=SPLIT)

    print("\n" + "=" * 124)
    print("COMBO DD control: recent-3000 combo + momentum STANDALONE count + deep worst-period")
    print("=" * 124)
    print(f"{'option':30} | {'combo n(mo)':>11} {'DD%':>6} {'PF':>5} {'SH':>5} {'ret%':>6} | "
          f"{'moStand':>7} | {'P1 PF/SH':>10} {'P2 PF/SH':>10} | flags")
    for label, over in OPTS.items():
        cr = run(cfg_for(over), recent)
        r = st(cr)
        mo_std = st(run(cfg_for(over, momentum_only=True), recent))["n"]
        a = st(run(cfg_for(over), p1))
        b = st(run(cfg_for(over), p2))
        ddok = "DD-OK" if r["dd"] >= -12.0 else "DD!! "
        fq = "FREQ" if mo_std > 50 else "FAIL"
        print(f"{label:30} | {r['n']:6d}(mo={mo_leg(cr):2d}) {r['dd']:6.1f} {r['pf']:5.2f} {r['sh']:5.2f} {r['ret']:6.0f} | "
              f"{mo_std:7d} | {a['pf']:5.2f}/{a['sh']:4.2f} {b['pf']:5.2f}/{b['sh']:4.2f} | {ddok} {fq}")


if __name__ == "__main__":
    main()
