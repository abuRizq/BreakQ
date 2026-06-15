"""Validate the HIGH-FREQUENCY squeeze redesign against overfitting.

CTO directive: squeeze must fire >50 trades STANDALONE in the recent 3000-bar
window, the overall combo must keep max-DD <= -12.0%, and the result must clear
QSIM/MOFP guardrails + worst-period robustness (no overfitting).

The recent-3000 frequency target is easy to hit by loosening gates; the DANGER
is loosening in a way that only works on the recent regime.  So every candidate
is judged on BOTH:

  * recent 3000 bars (limit=3000, the production window) -- the >50 target +
    standalone quality + the combo's overall DD;
  * the two INDEPENDENT deep-history regimes P1 (2019..2025-01) and P2
    (2025-01..now) -- worst-period PF>1.5 / SH>1.0 selection, the anti-overfit
    gate the whole project uses.

A candidate only "wins" if it hits >50 recent standalone trades AND the combo
keeps DD<=-12% AND it is not a deep-history drag (combo worst-period holds).

Usage: python scripts/validate_squeeze_redesign.py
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
SQ_FLOOR = 45.0   # per-strategy score floor for the squeeze overlay

# candidate squeeze gate sets (the redesign search) ---------------------------
PROD = dict(min_squeeze_bars=6, mom_atr_min=0.4, ci_min=39.0, ci_max=50.0)
CANDS = {
    "PROD (mb6 ci39-50 m0.4)":   PROD,
    "R capX62 (mb4 m0.3)":       dict(min_squeeze_bars=4, mom_atr_min=0.3, ci_min=0.0, ci_max=62.0),
    "R capX55 (mb4 m0.3)":       dict(min_squeeze_bars=4, mom_atr_min=0.3, ci_min=0.0, ci_max=55.0),
    "R noci   (mb4 m0.3)":       dict(min_squeeze_bars=4, mom_atr_min=0.3, ci_min=0.0, ci_max=200.0),
    "R capX62 (mb4 m0.4)":       dict(min_squeeze_bars=4, mom_atr_min=0.4, ci_min=0.0, ci_max=62.0),
    "R capX62 (mb5 m0.3)":       dict(min_squeeze_bars=5, mom_atr_min=0.3, ci_min=0.0, ci_max=62.0),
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


def cfg_for(sq, combo):
    c = load_config(CONFIG)
    c.risk.min_score_by_strategy = {"squeeze": SQ_FLOOR}
    c.strategies["squeeze"].update(enabled=True, **sq)
    if not combo:
        c.strategies["breakout"]["enabled"] = False
        c.strategies["momentum"]["enabled"] = False
    return c


def st(res):
    m = res.metrics
    if not m or not m.get("trades"):
        return dict(n=0, pf=0.0, sh=0.0, dd=0.0, ret=0.0)
    return dict(n=m["trades"], pf=round(m["profit_factor"], 2), sh=round(m["sharpe"], 2),
                dd=round(m["max_drawdown"] * 100, 1), ret=round(m["total_return"] * 100, 1))


def sq_leg(res):
    return sum(1 for t in res.trades if t.strategy == "squeeze")


def main():
    cfg = load_config(CONFIG)
    print("loading recent (3000) + deep (2019..now) ...")
    recent = load_recent(cfg)
    deep = load_deep(cfg)
    p1, p2 = slice_data(deep, hi=SPLIT), slice_data(deep, lo=SPLIT)

    print("\n" + "=" * 110)
    print("STANDALONE squeeze (per-strategy floor=45): recent freq + deep worst-period robustness")
    print("=" * 110)
    print(f"{'variant':26} | {'recent n':>8} {'PF':>5} {'SH':>5} {'DD%':>6} | "
          f"{'P1 PF/SH(n)':>16} {'P2 PF/SH(n)':>16} | worst PF/SH")
    for label, sq in CANDS.items():
        r = st(run(cfg_for(sq, combo=False), recent))
        a = st(run(cfg_for(sq, combo=False), p1))
        b = st(run(cfg_for(sq, combo=False), p2))
        wpf, wsh = min(a["pf"], b["pf"]), min(a["sh"], b["sh"])
        freq = "FREQ-OK" if r["n"] > 50 else "       "
        print(f"{label:26} | {r['n']:8d} {r['pf']:5.2f} {r['sh']:5.2f} {r['dd']:6.1f} | "
              f"{a['pf']:5.2f}/{a['sh']:4.2f}(n={a['n']:2d}) {b['pf']:5.2f}/{b['sh']:4.2f}(n={b['n']:2d}) | "
              f"{wpf:4.2f}/{wsh:4.2f} {freq}")

    print("\n" + "=" * 110)
    print("COMBO (breakout@55 + momentum@55 + squeeze@45): recent DD + deep worst-period")
    print("=" * 110)
    print(f"{'variant':26} | {'recent n(sq)':>12} {'DD%':>6} {'PF':>5} {'SH':>5} {'ret%':>6} | "
          f"{'P1 PF/SH':>10} {'P2 PF/SH':>10} | worst PF/SH")
    for label, sq in CANDS.items():
        cr = run(cfg_for(sq, combo=True), recent)
        r = st(cr)
        a = st(run(cfg_for(sq, combo=True), p1))
        b = st(run(cfg_for(sq, combo=True), p2))
        wpf, wsh = min(a["pf"], b["pf"]), min(a["sh"], b["sh"])
        ddok = "DD-OK" if r["dd"] >= -12.0 else "DD!! "
        wok = "PASS" if wpf > 1.5 and wsh > 1.0 else "fail"
        print(f"{label:26} | {r['n']:7d}(sq={sq_leg(cr):2d}) {r['dd']:6.1f} {r['pf']:5.2f} {r['sh']:5.2f} {r['ret']:6.0f} | "
              f"{a['pf']:5.2f}/{a['sh']:4.2f} {b['pf']:5.2f}/{b['sh']:4.2f} | {wpf:4.2f}/{wsh:4.2f} {ddok} {wok}")


if __name__ == "__main__":
    main()
