"""Momentum-only: join ledger entry features to CLOSED outcome R and find what
predicts realized R-multiple. Mirrors ledger_features.py but for strategy=momentum.

Usage: python scripts/momentum_features.py output/ledger/backtest_YYYYMMDD.jsonl
"""
from __future__ import annotations

import json
import sys

import numpy as np
import pandas as pd

path = sys.argv[1] if len(sys.argv) > 1 else "output/ledger/backtest_20260613.jsonl"

sig: dict = {}
out: dict = {}
with open(path, "r", encoding="utf-8") as fh:
    for line in fh:
        row = json.loads(line)
        sid = row["meta"]["signal_id"]
        if row["meta"]["row_type"] == "signal" and row["lifecycle"]["state"] == "QUALIFIED":
            f = row["features"]
            rec = {
                "symbol": row["signal"]["symbol"],
                "strategy": row["signal"]["strategy"],
                "direction": row["signal"]["direction"],
                "score": row["scoring"]["composite_score"],
                "adx": f["momentum_trend"]["adx"],
                "rsi": f["momentum_trend"]["rsi"],
                "vol_z": f["momentum_trend"]["vol_z"],
                "natr_rank": f["volatility"]["natr_rank"],
                "rs_rank": f["cross_sectional"]["rs_rank"],
            }
            rec.update({f"c_{k}": v for k, v in row["scoring"]["components"].items()})
            sf = f.get("strategy_features", {})
            for k, v in sf.items():
                rec[f"sf_{k}"] = v
            sig[sid] = rec
        elif row["meta"]["row_type"] == "update" and row["lifecycle"]["state"] == "CLOSED":
            out[sid] = {
                "r": row["execution"]["r_multiple"],
                "bars_held": row["execution"]["bars_held"],
                "reason": row["execution"]["terminal_reason"],
            }

rows = [{**sig[s], **out[s]} for s in out if s in sig]
df = pd.DataFrame(rows)
df = df[df.strategy == "momentum"].copy()
print(f"matched {len(df)} closed momentum trades with entry features\n")
print("available strategy_features columns:", [c for c in df.columns if c.startswith("sf_")])
print()


def pf(d):
    w = d.loc[d.r > 0, "r"].sum()
    l = -d.loc[d.r <= 0, "r"].sum()
    return w / l if l > 0 else float("inf")


print("=== feature correlation with R ===")
feats = ["score", "adx", "rsi", "vol_z", "natr_rank", "rs_rank",
         "c_trend", "c_momentum", "c_volume", "c_quality", "c_structure", "c_rs"]
feats += [c for c in df.columns if c.startswith("sf_")]
for f in feats:
    if f in df and df[f].notna().sum() > 10:
        c = df[[f, "r"]].dropna()
        if c[f].std() == 0:
            continue
        corr = np.corrcoef(c[f], c["r"])[0, 1]
        print(f"  {f:18s} corr={corr:+.3f}  (n={len(c)})")

print("\n=== tercile PF by feature ===")
for f in feats:
    if f not in df or df[f].notna().sum() < 30 or df[f].std() == 0:
        continue
    try:
        df["_q"] = pd.qcut(df[f], 3, labels=["lo", "mid", "hi"], duplicates="drop")
    except ValueError:
        continue
    g = df.groupby("_q", observed=True)
    pfs = g.apply(pf, include_groups=False).round(2)
    ns = g.size()
    rng = f"[{df[f].min():.2f},{df[f].max():.2f}]"
    print(f"  {f:18s} {rng:20s} " + "  ".join(f"{q}:pf={pfs[q]}(n={ns[q]})" for q in pfs.index))

print("\n=== by direction x rsi band ===")
for d in ["long", "short"]:
    bb = df[df.direction == d].copy()
    if len(bb) < 10:
        continue
    bb["rsi_b"] = pd.cut(bb.rsi, [0, 40, 50, 60, 70, 100])
    g = bb.groupby("rsi_b", observed=True)
    print(f"  {d}: " + "  ".join(
        f"{iv}:pf={pf(g.get_group(iv)):.2f}(n={len(g.get_group(iv))})" for iv in g.groups))

print("\n=== by direction x adx band ===")
for d in ["long", "short"]:
    bb = df[df.direction == d].copy()
    if len(bb) < 10:
        continue
    bb["adx_b"] = pd.cut(bb.adx, [0, 20, 25, 30, 40, 100])
    g = bb.groupby("adx_b", observed=True)
    print(f"  {d}: " + "  ".join(
        f"{iv}:pf={pf(g.get_group(iv)):.2f}(n={len(g.get_group(iv))})" for iv in g.groups))
