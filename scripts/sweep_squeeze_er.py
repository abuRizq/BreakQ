"""Redesign lever: efficiency-ratio floor (the momentum fix) on the squeeze.

Hypothesis: an er floor removes the low-efficiency (chop) releases that bleed in
the P1 (2019-21) regime CONSISTENTLY across regimes (as it did for momentum),
lifting combo worst-period PF>=1.50; lowering min_squeeze_bars to 3-4 preserves
the recent-window frequency so SQ standalone stays >50.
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
pd.set_option("display.width", 260)

CONFIG = "config/backtest-fundamentals.yaml"
DEEP_START = pd.Timestamp("2019-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")

CANDS = []
# push raw release rate (mb2) and pay for it with a firmer er floor -> margin on
# BOTH the >50 frequency target and the >=1.50 worst-period bar
for er in (0.20, 0.25, 0.30):
    CANDS.append((f"mb2 er{er} m0.4 f45",
                  dict(min_squeeze_bars=2, mom_atr_min=0.4, ci_max=62.0,
                       er_min=er, use_trend_filter=True), 45.0))
# the round-3 winner + a couple of neighbours for a margin/plateau check
CANDS.append(("mb3 er0.2 m0.4 f45", dict(min_squeeze_bars=3, mom_atr_min=0.4, ci_max=62.0, er_min=0.20, use_trend_filter=True), 45.0))
CANDS.append(("mb3 er0.2 m0.4 f43", dict(min_squeeze_bars=3, mom_atr_min=0.4, ci_max=62.0, er_min=0.20, use_trend_filter=True), 43.0))
CANDS.append(("mb2 er0.25 m0.4 f43", dict(min_squeeze_bars=2, mom_atr_min=0.4, ci_max=62.0, er_min=0.25, use_trend_filter=True), 43.0))
CANDS.append(("mb2 er0.3 m0.3 f45", dict(min_squeeze_bars=2, mom_atr_min=0.3, ci_max=62.0, er_min=0.30, use_trend_filter=True), 45.0))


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
        m = pd.Series(True, index=df.index)
        if lo is not None:
            m &= idx >= lo
        if hi is not None:
            m &= idx < hi
        out[s] = df[m.values].copy()
    return out


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(cfg, data):
    bt = Backtester(build(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe)


def cfg_for(sq, floor, combo):
    c = load_config(CONFIG)
    c.risk.min_score_by_strategy = {"squeeze": floor}
    c.strategies["squeeze"].update(min_squeeze_bars=6, mom_atr_min=0.0, ci_min=0.0,
                                   ci_max=200.0, er_min=0.0, use_trend_filter=False)
    c.strategies["squeeze"].update(enabled=True, **sq)
    if not combo:
        c.strategies["breakout"]["enabled"] = False
        c.strategies["momentum"]["enabled"] = False
    return c


def st(res):
    m = res.metrics
    if not m or not m.get("trades"):
        return dict(n=0, pf=0.0, sh=0.0, dd=0.0)
    return dict(n=m["trades"], pf=round(m["profit_factor"], 2), sh=round(m["sharpe"], 2),
                dd=round(m["max_drawdown"] * 100, 1))


def main():
    cfg = load_config(CONFIG)
    print("loading recent + deep ...")
    recent = load_recent(cfg)
    deep = load_deep(cfg)
    p1, p2 = slice_data(deep, hi=SPLIT), slice_data(deep, lo=SPLIT)

    print(f"\n{'variant':22} | {'SQrec':>5} {'sqPF':>5} | {'COMBO recent':>17} | "
          f"{'cP1 pf/sh':>10} {'cP2 pf/sh':>10} | worst    verdict")
    print("-" * 120)
    best = []
    for label, sq, floor in CANDS:
        sr = st(run(cfg_for(sq, floor, False), recent))
        cr = st(run(cfg_for(sq, floor, True), recent))
        cp1 = st(run(cfg_for(sq, floor, True), p1))
        cp2 = st(run(cfg_for(sq, floor, True), p2))
        wpf, wsh = min(cp1["pf"], cp2["pf"]), min(cp1["sh"], cp2["sh"])
        win = sr["n"] > 50 and cr["dd"] >= -12.0 and wpf >= 1.50 and wsh > 1.0
        v = "*** WIN ***" if win else (
            ("freqX " if sr["n"] <= 50 else "") + ("ddX " if cr["dd"] < -12 else "") +
            ("robX" if not (wpf >= 1.5 and wsh > 1.0) else ""))
        if win:
            best.append((label, sr["n"], wpf, cr))
        print(f"{label:22} | {sr['n']:4d}  {sr['pf']:4.2f} | n{cr['n']:3d} DD{cr['dd']:5.1f} pf{cr['pf']:.2f} sh{cr['sh']:.2f} | "
              f"{cp1['pf']:5.2f}/{cp1['sh']:4.2f} {cp2['pf']:5.2f}/{cp2['sh']:4.2f} | {wpf:.2f}/{wsh:.2f}  {v}")
    print(f"\nWINNERS ({len(best)}):")
    for b in best:
        print("  ", b[0], "SQ", b[1], "worstPF", b[2])


if __name__ == "__main__":
    main()
