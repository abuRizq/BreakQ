"""Find the Market Regime Classifier band that makes momentum effective in BOTH
regimes. Capture the raw momentum trade population (filters off) once per period
with causal regime features attached, then grid-scan a combined gate
(ER band + ADX exhaustion cap + choppiness cap) maximizing the WORST-period
gated PF, subject to a minimum trade count so the result is not a fluke.

Usage: python scripts/regime_gate_scan.py
"""
from __future__ import annotations

import logging

import pandas as pd

from regime_research import (SPLIT, attach, capture_trades, load_data,
                             regime_features, pf, split)
from breakq.config import load_config

logging.basicConfig(level=logging.WARNING)
pd.set_option("display.width", 260)


def gated(df, er_lo, er_hi, adx_max, ci_max):
    d = df.dropna(subset=["er", "adx_r", "ci"])
    m = (d.er >= er_lo) & (d.er <= er_hi) & (d.adx_r <= adx_max) & (d.ci <= ci_max)
    return d[m]


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    data = load_data(cfg0)
    feats, breadth = regime_features(data)
    p1 = attach(capture_trades(split(data, hi=SPLIT)), feats, breadth)
    p2 = attach(capture_trades(split(data, lo=SPLIT)), feats, breadth)
    print(f"raw: P1 n={len(p1)} PF={pf(p1):.2f}   P2 n={len(p2)} PF={pf(p2):.2f}\n")

    rows = []
    for er_lo in [0.0, 0.20, 0.25, 0.30, 0.35]:
        for er_hi in [0.60, 0.70, 0.80, 1.01]:
            for adx_max in [26, 30, 35, 99]:
                for ci_max in [45, 50, 55, 100]:
                    g1, g2 = gated(p1, er_lo, er_hi, adx_max, ci_max), gated(p2, er_lo, er_hi, adx_max, ci_max)
                    if len(g1) < 40 or len(g2) < 30:
                        continue
                    pf1, pf2 = pf(g1), pf(g2)
                    rows.append({"er_lo": er_lo, "er_hi": er_hi, "adx_max": adx_max, "ci_max": ci_max,
                                 "n1": len(g1), "PF1": round(pf1, 2),
                                 "n2": len(g2), "PF2": round(pf2, 2),
                                 "minPF": round(min(pf1, pf2), 2),
                                 "avgR1": round(g1.r.mean(), 3), "avgR2": round(g2.r.mean(), 3)})
    res = pd.DataFrame(rows).sort_values("minPF", ascending=False)
    print(res.head(25).to_string(index=False))


if __name__ == "__main__":
    main()
