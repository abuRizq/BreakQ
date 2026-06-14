"""Diagnose the squeeze strategy and find WHERE it bleeds (measure-first).

Directive (CTO): ruthlessly optimize the squeeze strategy to clear PF>1.50 and
Sharpe>1.00. Squeeze is currently DISABLED in production ("it drags"). Before any
fix we measure: how bad is it, and which cohort of trades is the bleed?

  PART A  baseline squeeze + a few quality-filter variants, across the deep
          history, the 3 independent regimes, and the production OOS split
          (P1 2023-05..2025-01, P2 2025-01..now). Worst-period selection.
            * 2023-05-01 .. 2025-01-29   (modern bull)
            * 2021-05-01 .. 2023-01-29   (bear)
            * 2019-05-01 .. 2021-01-29   (previous bull)

  PART B  trade autopsy of baseline squeeze on the deep history:
            * exit-reason mix + avg R per reason (where does it bleed?)
            * entry-feature decomposition: win%/avgR/pnl bucketed by trend
              alignment (vs EMA200), pre-release squeeze duration, momentum
              strength, volume z, Kaufman efficiency, choppiness -- which filter
              is missing?
            * direction skew, bars-held / whipsaw rate

Usage: python scripts/diagnose_squeeze.py
"""
from __future__ import annotations

import copy
import logging

import numpy as np
import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.indicators import (bollinger, choppiness_index, donchian,
                               efficiency_ratio, keltner, linreg_endpoint, sma,
                               streak_true)
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import enrich

from validate_regime_system import build, slice_data

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 280)
pd.set_option("display.max_columns", 40)

DEEP_START = pd.Timestamp("2019-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")
PERIODS = {
    "2023-05..2025-01 MODERN": ("2023-05-01", "2025-01-29"),
    "2021-05..2023-01 BEAR":   ("2021-05-01", "2023-01-29"),
    "2019-05..2021-01 PREVBULL": ("2019-05-01", "2021-01-29"),
}


def load_deep(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=20000, start=DEEP_START)
            for sym in cfg.scan.symbols}


def base_cfg():
    """Squeeze-isolated config (breakout & momentum off)."""
    c = load_config("config/backtest-fundamentals.yaml")
    c.strategies["breakout"]["enabled"] = False
    c.strategies["momentum"]["enabled"] = False
    c.strategies["squeeze"]["enabled"] = True
    return c


def sq_cfg(**over):
    c = base_cfg()
    c.strategies["squeeze"].update(over)
    return c


def run(c, data):
    bt = Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), c.scan.timeframe)


def row(res):
    m = res.metrics
    if not m or not m.get("trades"):
        return dict(n=0, wr=float("nan"), pf=float("nan"), sh=float("nan"),
                    ar=float("nan"), dd=float("nan"), ret=float("nan"), pnl=0.0)
    pnl = sum(t.pnl for t in res.trades)
    return dict(n=m["trades"], wr=m["win_rate"] * 100, pf=m["profit_factor"],
                sh=m["sharpe"], ar=m["avg_r"], dd=m["max_drawdown"] * 100,
                ret=m["total_return"] * 100, pnl=pnl)


def pr(tag, r):
    print(f"    {tag:20} n={r['n']:4d}  WR={r['wr']:5.1f}%  PF={r['pf']:5.2f}  "
          f"SH={r['sh']:6.2f}  avgR={r['ar']:+5.2f}  DD={r['dd']:6.1f}%  "
          f"ret={r['ret']:+8.1f}%")


VARIANTS = {
    "default":          lambda: sq_cfg(),
    "+trend":           lambda: sq_cfg(use_trend_filter=True),
    "+dur12":           lambda: sq_cfg(min_squeeze_bars=12),
    "+kc1.0":           lambda: sq_cfg(kc_mult=1.0),
    "+trend+dur12":     lambda: sq_cfg(use_trend_filter=True, min_squeeze_bars=12),
}


def matrix(data):
    print("=" * 122)
    print("PART A  -- squeeze baseline + quality-filter variants")
    print("=" * 122)

    # full + production OOS split (worst-period selection)
    p1 = slice_data(data, hi=SPLIT)
    p2 = slice_data(data, lo=SPLIT)
    print("\n  [full deep 2019..now]")
    for tag, mk in VARIANTS.items():
        pr(tag, row(run(mk(), data)))
    print("\n  [P1 2019..2025-01 OOS]  /  [P2 2025-01..now]  worst-period:")
    for tag, mk in VARIANTS.items():
        c = mk()
        r1, r2 = row(run(c, p1)), row(run(c, p2))
        worst_pf = min(r1["pf"], r2["pf"])
        worst_sh = min(r1["sh"], r2["sh"])
        ok = "PASS" if worst_pf > 1.5 and worst_sh > 1.0 else "fail"
        print(f"    {tag:20} P1 PF={r1['pf']:5.2f}/SH={r1['sh']:5.2f}(n={r1['n']})  "
              f"P2 PF={r2['pf']:5.2f}/SH={r2['sh']:5.2f}(n={r2['n']})  "
              f"worst PF={worst_pf:5.2f}/SH={worst_sh:5.2f}  {ok}")

    # the 3 independent regimes
    for label, (lo, hi) in PERIODS.items():
        d = slice_data(data, lo=pd.Timestamp(lo, tz="UTC"), hi=pd.Timestamp(hi, tz="UTC"))
        nsym = sum(1 for v in d.values() if len(v) > 220)
        print(f"\n  [{label}]  ({nsym} symbols)")
        for tag, mk in VARIANTS.items():
            pr(tag, row(run(mk(), d)))


def feature_lookup(data):
    """(symbol, ts) -> Series of squeeze-relevant entry features."""
    lut = {}
    for sym, df in data.items():
        f = enrich(df)
        h, l, c = f["high"], f["low"], f["close"]
        bb = bollinger(c, 20, 2.0)
        kc = keltner(h, l, c, 20, 1.5)
        on = (bb["upper"] < kc["upper"]) & (bb["lower"] > kc["lower"])
        dur = streak_true(on)
        basis = (donchian(h, l, 20)["mid"] + sma(c, 20)) / 2.0
        mom = linreg_endpoint(c - basis, 20)
        er = efficiency_ratio(c, 20)
        ci = choppiness_index(h, l, c, 14)
        atrv = f["atr"].where(f["atr"] > 0)
        sub = pd.DataFrame({
            "close": c, "ema_trend": f["ema_trend"],
            "trend_dist": (c - f["ema_trend"]) / atrv,   # +ve = above EMA200 (in ATRs)
            "dur_prev": dur.shift(1),                     # squeeze length before release
            "mom_atr": mom / atrv,                        # momentum strength in ATRs
            "vol_z": f["vol_z"], "er": er, "ci": ci, "adx": f["adx"],
        })
        for j, ts in enumerate(f.index):
            lut[(sym, ts)] = (j, sub.iloc[j])
    return lut


def autopsy(data):
    print("\n" + "=" * 122)
    print("PART B  -- squeeze (default) trade autopsy on the deep history")
    print("=" * 122)
    res = run(sq_cfg(), data)
    trades = res.trades
    m = res.metrics
    print(f"  squeeze default: {len(trades)} trades  WR={m['win_rate']*100:.2f}%  "
          f"PF={m['profit_factor']:.2f}  SH={m['sharpe']:.3f}  avgR={m['avg_r']:+.2f}")

    print("\n  --- exit-reason mix ---")
    by = {}
    for t in trades:
        by.setdefault(t.reason, []).append(t)
    print(f"    {'reason':16} {'n':>4} {'share':>7} {'win%':>6} {'avgR':>7} {'pnl':>11}")
    for reason, ts_ in sorted(by.items(), key=lambda kv: -len(kv[1])):
        n = len(ts_)
        wr = sum(1 for t in ts_ if t.pnl > 0) / n * 100
        ar = sum(t.r_multiple for t in ts_) / n
        pnl = sum(t.pnl for t in ts_)
        print(f"    {reason:16} {n:>4} {n/len(trades)*100:>6.1f}% {wr:>5.0f}% {ar:>+7.2f} {pnl:>+11.0f}")

    held = np.array([t.bars_held for t in trades if t.bars_held is not None], dtype=float)
    losers = [t for t in trades if t.pnl <= 0]
    fast = [t for t in losers if (t.bars_held or 0) <= 3]
    print("\n  --- holding period / whipsaw ---")
    print(f"    median bars held = {np.median(held):.0f}  ({np.median(held)*4/24:.1f} days)")
    print(f"    losers exiting <=3 bars (whipsaw): {len(fast)}/{len(losers)} "
          f"= {len(fast)/max(len(losers),1)*100:.0f}%")

    # direction skew
    print("\n  --- direction skew ---")
    for d in ("long", "short"):
        ds = [t for t in trades if t.direction == d]
        if ds:
            wr = sum(1 for t in ds if t.pnl > 0) / len(ds) * 100
            ar = sum(t.r_multiple for t in ds) / len(ds)
            pnl = sum(t.pnl for t in ds)
            print(f"    {d:5} n={len(ds):4d}  WR={wr:5.1f}%  avgR={ar:+.2f}  pnl={pnl:+.0f}")

    # entry-feature decomposition (signal bar = bar before the next-open fill)
    lut = feature_lookup(data)
    rows = []
    for t in trades:
        key = (t.symbol, pd.Timestamp(t.entry_ts))
        if key not in lut:
            continue
        j, _ = lut[key]
        sigj = j - 1
        sig_ts = data[t.symbol].index[sigj] if sigj >= 0 else t.entry_ts
        fr = lut.get((t.symbol, sig_ts), lut[key])[1]
        # trend alignment in trade direction: +ve = breakout WITH the EMA200 trend
        align = fr["trend_dist"] if t.direction == "long" else -fr["trend_dist"]
        mom_dir = fr["mom_atr"] if t.direction == "long" else -fr["mom_atr"]
        rows.append((t.direction, align, fr["dur_prev"], abs(mom_dir), fr["vol_z"],
                     fr["er"], fr["ci"], fr["adx"], t.pnl, t.r_multiple))
    df = pd.DataFrame(rows, columns=["dir", "align", "dur", "mom", "vol_z",
                                     "er", "ci", "adx", "pnl", "r"])

    def decomp(col, bins, labels, title):
        print(f"\n  --- by entry {title} ---")
        b = pd.cut(df[col], bins, labels=labels)
        g = df.groupby(b, observed=True)
        out = pd.DataFrame({
            "n": g.size(),
            "win%": g.apply(lambda x: (x.pnl > 0).mean() * 100, include_groups=False).round(0),
            "avgR": g.r.mean().round(3),
            "pnl": g.pnl.sum().round(0),
        })
        print(out.to_string())

    decomp("align", [-99, -2, 0, 2, 5, 99], ["<-2", "-2..0(against)", "0..2", "2..5", ">5(with)"],
           "trend alignment vs EMA200 (ATRs, +=WITH trend)")
    decomp("dur", [0, 8, 12, 20, 40, 999], ["6-8", "8-12", "12-20", "20-40", ">40"],
           "pre-release squeeze duration (bars)")
    decomp("mom", [-1, 0.5, 1, 2, 4, 999], ["<.5", ".5-1", "1-2", "2-4", ">4"],
           "momentum strength at release (ATRs)")
    decomp("vol_z", [-99, 0, 1, 2, 99], ["<0", "0-1", "1-2", ">2"], "volume z-score")
    decomp("er", [0, 0.2, 0.3, 0.45, 0.7, 2], ["<.2", ".2-.3", ".3-.45", ".45-.7", ">.7"],
           "Kaufman efficiency ratio")
    decomp("ci", [0, 38, 50, 62, 100], ["<38(trend)", "38-50", "50-62", ">62(chop)"],
           "choppiness index")


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    print("fetching deep history 2019-01 -> now (cached after first run)...")
    data = load_deep(cfg0)
    btc = data["BTCUSDT"]
    print(f"  BTCUSDT: {btc.index.min().date()} .. {btc.index.max().date()} ({len(btc)} bars)\n")
    matrix(data)
    autopsy(data)


if __name__ == "__main__":
    main()
