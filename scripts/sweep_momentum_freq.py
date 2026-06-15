"""Frequency-vs-robustness sweep for the momentum redesign.

Judge every candidate on BOTH:
  * recent 3000 bars (the >50 standalone-trade target + quality)
  * the two INDEPENDENT deep-history regimes P1 (2019..2025-01) and
    P2 (2025-01..now) -- worst-period PF>1.5 / SH>1.0 (the anti-overfit gate)

so a frequency boost that only works on the recent regime is exposed.

Usage: .venv/Scripts/python scripts/sweep_momentum_freq.py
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

# candidate momentum param overlays (applied over the production momentum block) -
# each explores a frequency lever while keeping the efficiency floor unless noted.
CANDS = {
    "PROD (er.50 pb6/.5 adx20)":  dict(),
    "pbWin 10":                   dict(pullback_window=10),
    "pbAtr 1.0":                  dict(pullback_atr=1.0),
    "pbWin10 pbAtr1.0":           dict(pullback_window=10, pullback_atr=1.0),
    "adxMin 15":                  dict(adx_min=15),
    "rsi wide":                   dict(rsi_long=(35.0, 80.0), rsi_short=(20.0, 65.0)),
    "all-cheap (pb10/1.0 adx15 rsi)": dict(pullback_window=10, pullback_atr=1.0, adx_min=15,
                                           rsi_long=(35.0, 80.0), rsi_short=(20.0, 65.0)),
    "er .40":                     dict(regime_er_min=0.40),
    "er .35":                     dict(regime_er_min=0.35),
    "ci 45":                      dict(regime_ci_max=45.0),
    "er.40 +all-cheap":           dict(regime_er_min=0.40, pullback_window=10, pullback_atr=1.0,
                                       adx_min=15, rsi_long=(35.0, 80.0), rsi_short=(20.0, 65.0)),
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


def cfg_for(over):
    c = load_config(CONFIG)
    c.strategies["breakout"]["enabled"] = False
    c.strategies["squeeze"]["enabled"] = False
    c.strategies["momentum"]["enabled"] = True
    c.strategies["momentum"].update(over)
    return c


def st(res):
    m = res.metrics
    if not m or not m.get("trades"):
        return dict(n=0, pf=0.0, sh=0.0, dd=0.0, ret=0.0)
    return dict(n=m["trades"], pf=round(m["profit_factor"], 2), sh=round(m["sharpe"], 2),
                dd=round(m["max_drawdown"] * 100, 1), ret=round(m["total_return"] * 100, 1))


def main():
    cfg = load_config(CONFIG)
    print("loading recent (3000) + deep (2019..now) ...")
    recent = load_recent(cfg)
    deep = load_deep(cfg)
    p1, p2 = slice_data(deep, hi=SPLIT), slice_data(deep, lo=SPLIT)

    print("\n" + "=" * 118)
    print("STANDALONE momentum: recent-3000 frequency + deep worst-period robustness")
    print("=" * 118)
    print(f"{'variant':34} | {'recent n':>8} {'PF':>5} {'SH':>5} {'DD%':>6} | "
          f"{'P1 PF/SH(n)':>16} {'P2 PF/SH(n)':>16} | worst PF/SH  flags")
    for label, over in CANDS.items():
        r = st(run(cfg_for(over), recent))
        a = st(run(cfg_for(over), p1))
        b = st(run(cfg_for(over), p2))
        wpf, wsh = min(a["pf"], b["pf"]), min(a["sh"], b["sh"])
        freq = "FREQ" if r["n"] > 50 else "    "
        rob = "ROB" if (wpf > 1.5 and wsh > 1.0) else "   "
        print(f"{label:34} | {r['n']:8d} {r['pf']:5.2f} {r['sh']:5.2f} {r['dd']:6.1f} | "
              f"{a['pf']:5.2f}/{a['sh']:4.2f}(n={a['n']:3d}) {b['pf']:5.2f}/{b['sh']:4.2f}(n={b['n']:3d}) | "
              f"{wpf:4.2f}/{wsh:4.2f}  {freq} {rob}")


if __name__ == "__main__":
    main()
