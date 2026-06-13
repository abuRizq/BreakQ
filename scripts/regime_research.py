"""Market Regime Classifier research: is momentum's edge CAUSALLY detectable?

Momentum is regime luck only if you can't tell ex-ante which regime you're in.
This tests the opposite hypothesis: compute causal regime features at each
entry bar (Kaufman efficiency ratio, choppiness index, ADX, EMA200 slope,
universe breadth) and ask whether they separate winning momentum trades from
losing ones CONSISTENTLY across BOTH regimes (P1 2023-05..2025-01 vs P2
2025-01..2026-06). A feature that ranks trades the same way in both periods is
a tradeable regime gate; one that flips is regime luck.

Usage: python scripts/regime_research.py
"""
from __future__ import annotations

import copy
import logging

import numpy as np
import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.indicators import choppiness_index, efficiency_ratio
from breakq.signals import REGISTRY, enrich

logging.basicConfig(level=logging.WARNING)
pd.set_option("display.width", 260)

CONFIG = "config/backtest-fundamentals.yaml"
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")
FETCH = 7000
ER_N = 20
CI_N = 14
SLOPE_N = 20


class CaptureLedger:
    def __init__(self):
        self.rows = []

    def write(self, row):
        self.rows.append(row)

    def flush(self):
        pass

    def close(self):
        pass


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=FETCH)
            for sym in cfg.scan.symbols}


def split(data, lo=None, hi=None):
    out = {}
    for sym, df in data.items():
        idx = pd.to_datetime(df.index, utc=True)
        m = pd.Series(True, index=df.index)
        if lo is not None:
            m &= idx >= lo
        if hi is not None:
            m &= idx < hi
        out[sym] = df[m.values].copy()
    return out


def regime_features(data):
    """Per (symbol, ts) causal regime features, plus a universe-breadth series."""
    feats = {}
    breadth_parts = []
    for sym, df in data.items():
        f = enrich(df)
        h, l, c = f["high"], f["low"], f["close"]
        er = efficiency_ratio(c, ER_N)
        ci = choppiness_index(h, l, c, CI_N)
        slope = (f["ema_trend"] - f["ema_trend"].shift(SLOPE_N)) / f["atr"].where(f["atr"] > 0)
        above = (c > f["ema_trend"]).astype(float)
        d = pd.DataFrame({"er": er, "ci": ci, "adx": f["adx"], "slope": slope.abs(),
                          "natr_rank": f["natr_rank"], "above200": above},
                         index=f.index)
        feats[sym] = d
        breadth_parts.append(above.rename(sym))
    # universe breadth = fraction of symbols above their EMA200 at each ts
    breadth = pd.concat(breadth_parts, axis=1).mean(axis=1)
    return feats, breadth


def capture_trades(data):
    cfg = load_config(CONFIG)
    m = cfg.strategies["momentum"]
    m["enabled"] = True
    m["max_stack_atr"] = 99.0
    m["max_adx"] = 99.0
    m["adx_min"] = 20
    m["trend_slope_bars"] = 0
    cfg.strategies["breakout"]["enabled"] = False
    cfg.strategies["squeeze"]["enabled"] = False
    cfg.risk.min_score = 0.0
    strat = [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]
    cap = CaptureLedger()
    Backtester(strat, cfg, calendar="crypto", ledger=cap).run(copy.deepcopy(data), cfg.scan.timeframe)
    sig, closed = {}, {}
    for row in cap.rows:
        sid = row["meta"]["signal_id"]
        if row["meta"]["row_type"] == "signal" and row["lifecycle"]["state"] == "QUALIFIED":
            sig[sid] = {"symbol": row["signal"]["symbol"],
                        "ts": pd.Timestamp(row["signal"]["ts"]),
                        "direction": row["signal"]["direction"]}
        elif row["meta"]["row_type"] == "update" and row["lifecycle"]["state"] == "CLOSED":
            closed[sid] = row["execution"]["r_multiple"]
    return [{**sig[s], "r": closed[s]} for s in closed if s in sig]


def attach(trades, feats, breadth):
    rows = []
    for t in trades:
        d = feats.get(t["symbol"])
        if d is None or t["ts"] not in d.index:
            continue
        fr = d.loc[t["ts"]]
        rows.append({**t, "er": fr["er"], "ci": fr["ci"], "adx_r": fr["adx"],
                     "slope": fr["slope"], "natr_rank": fr["natr_rank"],
                     "breadth": breadth.get(t["ts"], np.nan)})
    return pd.DataFrame(rows)


def pf(d):
    loss = -d.loc[d.r <= 0, "r"].sum()
    return d.loc[d.r > 0, "r"].sum() / loss if loss > 0 else float("inf")


def terciles(df, f):
    d = df[[f, "r"]].dropna()
    if len(d) < 24 or d[f].std() == 0:
        return None
    d = d.copy()
    try:
        d["_q"] = pd.qcut(d[f], 3, labels=["lo", "mid", "hi"], duplicates="drop")
    except ValueError:
        return None
    g = d.groupby("_q", observed=True)
    return {q: (round(pf(g.get_group(q)), 2), len(g.get_group(q))) for q in g.groups}


def main():
    cfg0 = load_config(CONFIG)
    data = load_data(cfg0)
    feats, breadth = regime_features(data)

    p1 = attach(capture_trades(split(data, hi=SPLIT)), feats, breadth)
    p2 = attach(capture_trades(split(data, lo=SPLIT)), feats, breadth)
    print(f"P1 trades: {len(p1)}   P2 trades: {len(p2)}")
    print(f"overall momentum PF: P1={pf(p1):.2f}  P2={pf(p2):.2f}\n")

    print(f"{'feature':10s} {'P1 lo/mid/hi PF':28s} {'P2 lo/mid/hi PF':28s}  consistent?")
    for f in ["er", "ci", "adx_r", "slope", "natr_rank", "breadth"]:
        t1, t2 = terciles(p1, f), terciles(p2, f)
        if not t1 or not t2:
            print(f"{f:10s} (insufficient data)")
            continue
        s1 = " ".join(f"{q}:{t1[q][0]}" for q in ["lo", "mid", "hi"] if q in t1)
        s2 = " ".join(f"{q}:{t2[q][0]}" for q in ["lo", "mid", "hi"] if q in t2)
        # consistent if hi-tercile beats lo-tercile in the SAME direction both periods
        def spread(t):
            if "hi" in t and "lo" in t:
                return t["hi"][0] - t["lo"][0]
            return 0.0
        consistent = "YES" if spread(t1) * spread(t2) > 0 and abs(spread(t1)) > 0.15 and abs(spread(t2)) > 0.15 else ""
        print(f"{f:10s} {s1:28s} {s2:28s}  {consistent}")

    # The key gate test: split each period by a regime threshold and see if the
    # "trend regime" subset clears PF>1.5 in BOTH periods while the rest doesn't.
    print("\n=== gate test: momentum PF when regime is favourable vs not ===")
    for f, op, thr in [("er", ">=", 0.30), ("ci", "<=", 50.0), ("adx_r", ">=", 25.0),
                       ("breadth", ">=", 0.50)]:
        for label, df in [("P1", p1), ("P2", p2)]:
            d = df.dropna(subset=[f])
            on = d[d[f] >= thr] if op == ">=" else d[d[f] <= thr]
            off = d[d[f] < thr] if op == ">=" else d[d[f] > thr]
            print(f"  {f}{op}{thr} {label}: ON PF={pf(on):.2f}(n={len(on)})  "
                  f"OFF PF={pf(off):.2f}(n={len(off)})")
        print()


if __name__ == "__main__":
    main()
