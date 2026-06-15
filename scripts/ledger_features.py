"""Join ledger signal rows (entry features) to CLOSED rows (outcome R) and
find which entry-time features predict trade R-multiple."""
from __future__ import annotations

import json
import sys

import numpy as np
import pandas as pd

path = sys.argv[1] if len(sys.argv) > 1 else "output/ledger/backtest_20260612.jsonl"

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
                "adx": f["velocity_trend"]["adx"],
                "rsi": f["velocity_trend"]["rsi"],
                "vol_z": f["velocity_trend"]["vol_z"],
                "natr_rank": f["volatility"]["natr_rank"],
                "rs_rank": f["cross_sectional"]["rs_rank"],
            }
            rec.update({f"c_{k}": v for k, v in row["scoring"]["components"].items()})
            sf = f.get("strategy_features", {})
            rec["chan_w"] = sf.get("channel_width_atr")
            sig[sid] = rec
        elif row["meta"]["row_type"] == "update" and row["lifecycle"]["state"] == "CLOSED":
            out[sid] = {
                "r": row["execution"]["r_multiple"],
                "bars_held": row["execution"]["bars_held"],
                "reason": row["execution"]["terminal_reason"],
            }

rows = [{**sig[s], **out[s]} for s in out if s in sig]
df = pd.DataFrame(rows)
print(f"matched {len(df)} closed trades with entry features\n")


def pf(d):
    w = d.loc[d.r > 0, "r"].sum()
    l = -d.loc[d.r <= 0, "r"].sum()
    return w / l if l > 0 else float("inf")


# Spearman-ish: correlation of each feature with R
print("=== feature correlation with R (filled trades) ===")
feats = ["score", "adx", "rsi", "vol_z", "natr_rank", "rs_rank", "chan_w",
         "c_trend", "c_velocity", "c_volume", "c_quality", "c_structure", "c_rs"]
for f in feats:
    if f in df and df[f].notna().sum() > 10:
        c = df[[f, "r"]].dropna()
        corr = np.corrcoef(c[f], c["r"])[0, 1]
        print(f"  {f:14s} corr={corr:+.3f}")

print("\n=== tercile PF by feature (breakout only) ===")
b = df[df.strategy == "breakout"].copy()
for f in ["adx", "rsi", "vol_z", "natr_rank", "rs_rank", "chan_w", "c_quality", "c_structure"]:
    if f not in b or b[f].notna().sum() < 30:
        continue
    try:
        b["_q"] = pd.qcut(b[f], 3, labels=["lo", "mid", "hi"], duplicates="drop")
    except ValueError:
        continue
    g = b.groupby("_q", observed=True)
    pfs = g.apply(pf, include_groups=False).round(2)
    ns = g.size()
    rng = f"[{b[f].min():.1f},{b[f].max():.1f}]"
    print(f"  {f:14s} {rng:18s} " + "  ".join(f"{q}:pf={pfs[q]}(n={ns[q]})" for q in pfs.index))

print("\n=== breakout by direction x rsi band ===")
for d in ["long", "short"]:
    bb = b[b.direction == d].copy()
    if len(bb) < 10:
        continue
    bb["rsi_b"] = pd.cut(bb.rsi, [0, 40, 50, 60, 70, 100])
    g = bb.groupby("rsi_b", observed=True)
    print(f"  {d}: " + "  ".join(
        f"{iv}:pf={pf(g.get_group(iv)):.2f}(n={len(g.get_group(iv))})" for iv in g.groups))
