"""Breakout-continuation redesign sweep for momentum.

The pullback-resume entry structurally throttles frequency inside the high-
efficiency regime (straight trends rarely pull back to EMA21).  This sweep tests
the new entry_mode="breakout"/"both" path -- a fresh N-bar-high breakout WITH the
stacked trend, behind the SAME er>=0.50 regime gate -- so frequency is lifted
without loosening the cross-regime quality floor.

Every candidate is judged on recent-3000 frequency AND deep P1/P2 worst-period
(the anti-overfit gate). Also reports the momentum score floor sensitivity (a
breakout entry has no pullback, so its `structure` component is low and the
global 55 cutoff may starve it -- the same throttle the squeeze hit).

Usage: .venv/Scripts/python scripts/sweep_momentum_breakout.py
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

# (momentum-overlay, score-floor) candidates -------------------------------------
# Focus: stack the QUALITY-PRESERVING levers (ci cap, shallower pullback depth,
# adx floor) that each added trades WITHOUT degrading PF, then top up with a
# longer-lookback (higher-quality) breakout only if needed. er stays at 0.50.
_WIN = dict(regime_ci_max=50.0, pullback_atr=2.0, adx_min=15)
CANDS = {
    "PROD pullback (er.50)":            (dict(), 55.0),
    "WIN ci50 pbAtr2.0 adx15":        (_WIN, 55.0),
    "WIN + both bo50 floor50":        ({**_WIN, "entry_mode": "both", "breakout_lookback": 50}, 50.0),
    "WIN + both bo60 floor50":        ({**_WIN, "entry_mode": "both", "breakout_lookback": 60}, 50.0),
    "WIN + both bo80 floor50":        ({**_WIN, "entry_mode": "both", "breakout_lookback": 80}, 50.0),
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


def cfg_for(over, floor):
    c = load_config(CONFIG)
    c.strategies["breakout"]["enabled"] = False
    c.strategies["squeeze"]["enabled"] = False
    c.strategies["momentum"]["enabled"] = True
    c.strategies["momentum"].update(over)
    c.risk.min_score_by_strategy = {"momentum": float(floor)}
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

    print("\n" + "=" * 122)
    print("STANDALONE momentum redesign: recent-3000 frequency + deep worst-period robustness")
    print("=" * 122)
    print(f"{'variant':34} | {'recent n':>8} {'PF':>5} {'SH':>5} {'DD%':>6} | "
          f"{'P1 PF/SH(n)':>17} {'P2 PF/SH(n)':>17} | worst PF/SH  flags")
    for label, (over, floor) in CANDS.items():
        r = st(run(cfg_for(over, floor), recent))
        a = st(run(cfg_for(over, floor), p1))
        b = st(run(cfg_for(over, floor), p2))
        wpf, wsh = min(a["pf"], b["pf"]), min(a["sh"], b["sh"])
        freq = "FREQ" if r["n"] > 50 else "    "
        rob = "ROB" if (wpf > 1.5 and wsh > 1.0) else "   "
        print(f"{label:34} | {r['n']:8d} {r['pf']:5.2f} {r['sh']:5.2f} {r['dd']:6.1f} | "
              f"{a['pf']:5.2f}/{a['sh']:4.2f}(n={a['n']:3d}) {b['pf']:5.2f}/{b['sh']:4.2f}(n={b['n']:3d}) | "
              f"{wpf:4.2f}/{wsh:4.2f}  {freq} {rob}")


if __name__ == "__main__":
    main()
