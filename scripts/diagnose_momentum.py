"""Diagnose the momentum strategy's modern-regime ALPHA FAILURE.

Directive: momentum isolated on 2023-05..2025-01 posts win-rate 39.69% /
Sharpe 0.210 -- an operational failure during a structural bull market. This
script does the mandated measure-first work BEFORE any fix:

  PART A  the mandated 3x3 matrix: 3 periods x {breakout, momentum, combo}
          (+ raw/ungated momentum for contrast). Reproduces the cited figure.
            * 2023-05-01 .. 2025-01-29   (modern -- the cited failure)
            * 2021-05-01 .. 2023-01-29   (bear)
            * 2019-05-01 .. 2021-01-29   (previous bull)

  PART B  trade autopsy of momentum-isolated in the modern regime:
            * exit-reason mix + avg R per reason (where does it bleed?)
            * entry-feature decomposition: win%/avgR/pnl bucketed by entry
              RSI, ADX, Kaufman efficiency, EMA-stack spread (which filter
              is throwing away the bull market?)
            * bars-held / whipsaw rate (fast losers = whipsaw)
            * trend PARTICIPATION: clean-uptrend bars vs actual entries (lag)

Usage: python scripts/diagnose_momentum.py
"""
from __future__ import annotations

import copy
import logging

import numpy as np
import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.indicators import choppiness_index, efficiency_ratio, ema
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import REGISTRY, enrich

from validate_regime_system import cfgfor, build, slice_data

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 280)
pd.set_option("display.max_columns", 40)

DEEP_START = pd.Timestamp("2019-01-01", tz="UTC")
PERIODS = {
    "2023-05..2025-01 MODERN(cited)": ("2023-05-01", "2025-01-29"),
    "2021-05..2023-01 BEAR":          ("2021-05-01", "2023-01-29"),
    "2019-05..2021-01 PREV-BULL":     ("2019-05-01", "2021-01-29"),
}


def load_deep(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    out = {}
    for sym in cfg.scan.symbols:
        out[sym] = provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=20000, start=DEEP_START)
    return out


def run(c, data):
    bt = Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), c.scan.timeframe)


def momo_cfg(**over):
    """Momentum-isolated config (breakout off), with overrides on the momentum block."""
    c = cfgfor("regime_momentum")
    c.strategies["momentum"].update(over)
    return c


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
    print(f"    {tag:16} n={r['n']:4d}  WR={r['wr']:5.1f}%  PF={r['pf']:5.2f}  "
          f"SH={r['sh']:6.2f}  avgR={r['ar']:+5.2f}  DD={r['dd']:6.1f}%  "
          f"ret={r['ret']:+8.1f}%  pnl={r['pnl']:+11.0f}")


# ─────────────────────────────────────────────────────────── PART A: matrix
def matrix(data):
    print("=" * 116)
    print("PART A  -- mandated 3x3 matrix: period x {breakout, momentum(gated), raw-momentum, combo}")
    print("=" * 116)
    profiles = {
        "breakout":        lambda: cfgfor("breakout"),
        "momentum(er.25)": lambda: momo_cfg(regime_er_min=0.25),   # the FAILED baseline
        "momentum(er.50)": lambda: momo_cfg(regime_er_min=0.50),   # the efficiency-floor FIX
        "raw-momentum":    lambda: momo_cfg(regime_gate=False, max_adx=99.0),
        "combo":           lambda: cfgfor("combo"),
    }
    for label, (lo, hi) in PERIODS.items():
        d = slice_data(data, lo=pd.Timestamp(lo, tz="UTC"), hi=pd.Timestamp(hi, tz="UTC"))
        nsym = sum(1 for v in d.values() if len(v) > 220)
        print(f"\n  [{label}]  ({nsym} symbols with data)")
        for tag, mk in profiles.items():
            pr(tag, row(run(mk(), d)))


# ─────────────────────────────────────────────────── PART B: trade autopsy
def feature_lookup(data):
    """(symbol, ts) -> dict of signal-bar features for entry attribution."""
    lut = {}
    for sym, df in data.items():
        f = enrich(df)
        c = f["close"]
        ef, em, es = ema(c, 8), ema(c, 21), ema(c, 50)
        er = efficiency_ratio(c, 20)
        ci = choppiness_index(f["high"], f["low"], c, 14)
        spread = (ef - es) / f["atr"].where(f["atr"] > 0)
        sub = pd.DataFrame({"rsi": f["rsi"], "adx": f["adx"], "er": er, "ci": ci,
                            "spread": spread, "ema_trend": f["ema_trend"], "close": c})
        for j, ts in enumerate(f.index):
            lut[(sym, ts)] = (j, sub.iloc[j])
    return lut


def autopsy(data):
    print("\n" + "=" * 116)
    print("PART B  -- momentum-isolated (gated) trade autopsy on the MODERN regime 2023-05..2025-01")
    print("=" * 116)
    lo, hi = PERIODS["2023-05..2025-01 MODERN(cited)"]
    d = slice_data(data, lo=pd.Timestamp(lo, tz="UTC"), hi=pd.Timestamp(hi, tz="UTC"))
    res = run(momo_cfg(regime_er_min=0.25), d)  # autopsy the FAILED baseline (er=0.25)
    trades = res.trades
    print(f"  momentum-isolated: {len(trades)} trades, "
          f"WR={res.metrics['win_rate']*100:.2f}%  SH={res.metrics['sharpe']:.3f}  "
          f"PF={res.metrics['profit_factor']:.2f}  avgR={res.metrics['avg_r']:+.2f}")

    # exit-reason mix
    print("\n  --- exit-reason mix (where it ends) ---")
    er_rows = {}
    for t in trades:
        er_rows.setdefault(t.reason, []).append(t)
    print(f"    {'reason':16} {'n':>4} {'share':>7} {'win%':>6} {'avgR':>7} {'pnl':>11}")
    for reason, ts_ in sorted(er_rows.items(), key=lambda kv: -len(kv[1])):
        n = len(ts_)
        wr = sum(1 for t in ts_ if t.pnl > 0) / n * 100
        ar = sum(t.r_multiple for t in ts_) / n
        pnl = sum(t.pnl for t in ts_)
        print(f"    {reason:16} {n:>4} {n/len(trades)*100:>6.1f}% {wr:>5.0f}% {ar:>+7.2f} {pnl:>+11.0f}")

    # bars-held / whipsaw
    held = np.array([t.bars_held for t in trades if t.bars_held is not None], dtype=float)
    losers = [t for t in trades if t.pnl <= 0]
    fast_losers = [t for t in losers if (t.bars_held or 0) <= 3]
    print("\n  --- holding period / whipsaw ---")
    print(f"    median bars held = {np.median(held):.0f}  (4h bars; {np.median(held)*4/24:.1f} days)")
    print(f"    losers exiting <=3 bars (whipsaw): {len(fast_losers)}/{len(losers)} "
          f"= {len(fast_losers)/max(len(losers),1)*100:.0f}% of all losers")

    # entry-feature decomposition
    lut = feature_lookup(data)
    rows = []
    for t in trades:
        # signal bar = the bar BEFORE the fill (fill is next-bar open)
        key = (t.symbol, pd.Timestamp(t.entry_ts))
        if key not in lut:
            continue
        j, _ = lut[key]
        f = lut[(t.symbol, t.entry_ts)][1]
        sigj = j - 1
        sig_ts = data[t.symbol].index[sigj] if sigj >= 0 else t.entry_ts
        fr = lut.get((t.symbol, sig_ts), (j, f))[1]
        rows.append((t.direction, fr["rsi"], fr["adx"], fr["er"], fr["ci"], fr["spread"],
                     t.pnl, t.r_multiple))
    df = pd.DataFrame(rows, columns=["dir", "rsi", "adx", "er", "ci", "spread", "pnl", "r"])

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

    longs = df[df.dir == "long"]
    if len(longs):
        gl = longs.copy()
        gl_desc = gl.describe()[["rsi", "adx", "er", "spread"]].round(2)
        print("\n  --- LONG entry-feature distribution (mean/quartiles) ---")
        print(gl_desc.loc[["mean", "25%", "50%", "75%", "max"]].to_string())

    decomp("rsi", [0, 50, 60, 70, 80, 200], ["<50", "50-60", "60-70", "70-80", ">80"], "RSI (entry bar)")
    decomp("adx", [0, 20, 25, 30, 40, 200], ["<20", "20-25", "25-30", "30-40", ">40"], "ADX (entry bar)")
    decomp("er", [0, 0.25, 0.35, 0.5, 0.7, 2], ["<.25", ".25-.35", ".35-.5", ".5-.7", ">.7"], "efficiency ratio")
    decomp("spread", [-99, 1, 2, 3, 5, 99], ["<1", "1-2", "2-3", "3-5", ">5"], "EMA-stack spread (ATRs, extension)")

    # participation / lag: clean uptrend bars vs entries actually taken
    print("\n  --- trend PARTICIPATION (lag): how much of the clean uptrend we sit out ---")
    elig_total = 0
    for sym, dfsym in d.items():
        if len(dfsym) < 220:
            continue
        f = enrich(dfsym)
        c = f["close"]
        ef, em, es = ema(c, 8), ema(c, 21), ema(c, 50)
        er = efficiency_ratio(c, 20)
        stack_up = (ef > em) & (em > es) & (c > f["ema_trend"])
        eligible = stack_up & (er >= 0.25) & (f["adx"] >= 20) & (f["adx"] <= 30)
        elig_total += int(eligible.sum())
    n_long_entries = len(longs)
    print(f"    clean-uptrend eligible bars (stack-up & er>=.25 & 20<=adx<=30): {elig_total}")
    print(f"    actual long momentum entries: {n_long_entries}")
    if n_long_entries:
        print(f"    eligible bars per long entry: {elig_total / n_long_entries:.0f}  "
              f"(high => we sit out most of the qualifying trend = LAG)")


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
