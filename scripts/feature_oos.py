"""Does the momentum edge GENERALIZE across regimes? Run the strategy with all
hard filters OFF on P1 (2023-05..2025-01) and P2 (2025-01..2026-06) separately,
capture the ledger in-memory, and compare feature->R (tercile PF) side by side.
A feature that drives the edge in BOTH periods is a real, tradeable signal; one
that flips sign between periods is regime luck and must not be used as a filter.

Usage: python scripts/feature_oos.py
"""
from __future__ import annotations

import copy
import logging

import numpy as np
import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.signals import REGISTRY

logging.basicConfig(level=logging.WARNING)
pd.set_option("display.width", 240)

CONFIG = "config/backtest-fundamentals.yaml"
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")
FETCH = 7000


class CaptureLedger:
    def __init__(self):
        self.rows = []

    def write(self, row):
        self.rows.append(row)

    def flush(self):
        pass

    def close(self):
        pass

    @property
    def rows_written(self):
        return len(self.rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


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


def run_capture(data):
    cfg = load_config(CONFIG)
    # filters OFF, low min_score: observe the RAW signal population
    m = cfg.strategies["momentum"]
    m["max_stack_atr"] = 99.0
    m["max_adx"] = 99.0
    m["adx_min"] = 20
    cfg.strategies["breakout"]["enabled"] = False
    cfg.strategies["squeeze"]["enabled"] = False
    cfg.risk.min_score = 0.0
    strat = [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]
    cap = CaptureLedger()
    Backtester(strat, cfg, calendar="crypto", ledger=cap).run(copy.deepcopy(data), cfg.scan.timeframe)
    return cap.rows


def to_frame(rows):
    sig, out = {}, {}
    for row in rows:
        sid = row["meta"]["signal_id"]
        if row["meta"]["row_type"] == "signal" and row["lifecycle"]["state"] == "QUALIFIED":
            f = row["features"]
            ef = f["momentum_trend"]
            rec = {"direction": row["signal"]["direction"], "score": row["scoring"]["composite_score"],
                   "adx": ef["adx"], "rsi": ef["rsi"], "vol_z": ef["vol_z"],
                   "natr_rank": f["volatility"]["natr_rank"]}
            rec.update({f"c_{k}": v for k, v in row["scoring"]["components"].items()})
            sf = f.get("strategy_features", {})
            rec["stack_spread"] = sf.get("ema_stack_spread_atr")
            sig[sid] = rec
        elif row["meta"]["row_type"] == "update" and row["lifecycle"]["state"] == "CLOSED":
            out[sid] = {"r": row["execution"]["r_multiple"]}
    return pd.DataFrame([{**sig[s], **out[s]} for s in out if s in sig])


def pf(d):
    l = -d.loc[d.r <= 0, "r"].sum()
    return d.loc[d.r > 0, "r"].sum() / l if l > 0 else float("inf")


def terciles(df, f):
    d = df[[f, "r"]].dropna()
    if len(d) < 30 or d[f].std() == 0:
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
    p1 = to_frame(run_capture(split(data, hi=SPLIT)))
    p2 = to_frame(run_capture(split(data, lo=SPLIT)))
    print(f"P1 closed trades: {len(p1)}   P2 closed trades: {len(p2)}\n")

    print(f"overall PF: P1={pf(p1):.2f}  P2={pf(p2):.2f}")
    print(f"avg R:      P1={p1.r.mean():+.3f}  P2={p2.r.mean():+.3f}\n")

    feats = ["adx", "rsi", "vol_z", "natr_rank", "stack_spread",
             "c_trend", "c_momentum", "c_volume", "c_quality", "c_structure", "score"]
    print(f"{'feature':14s} {'P1 lo/mid/hi':30s} {'P2 lo/mid/hi':30s}")
    for f in feats:
        t1, t2 = terciles(p1, f), terciles(p2, f)
        if not t1 or not t2:
            continue
        s1 = " ".join(f"{q}:{t1[q][0]}" for q in ["lo", "mid", "hi"] if q in t1)
        s2 = " ".join(f"{q}:{t2[q][0]}" for q in ["lo", "mid", "hi"] if q in t2)
        print(f"{f:14s} {s1:30s} {s2:30s}")

    print("\n=== by direction (PF) ===")
    for d in ["long", "short"]:
        print(f"  {d:6s} P1={pf(p1[p1.direction==d]):.2f}(n={len(p1[p1.direction==d])})  "
              f"P2={pf(p2[p2.direction==d]):.2f}(n={len(p2[p2.direction==d])})")


if __name__ == "__main__":
    main()
