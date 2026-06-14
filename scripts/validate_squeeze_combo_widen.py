"""Confirm the squeeze ci_min 40->39 widening is robust, not carried by one coin
or one window, before it lands in production.

sweep_squeeze_combo.py showed ci39-50 strictly dominates the production ci40-50
squeeze band inside the 3-way combo (Sharpe 2.00->2.05, DD -16.4%->-15.4%,
worst-period PF 1.63->1.66, squeeze leg +0.46R->+0.57R). This stresses that pick:

  1. drop-one-symbol: PROD vs WIDEN, full PF/SH/DD -- is one coin carrying the gain?
  2. half-year slices: does any window regress under the wider band?
  3. both independent regimes (P1/P2) head to head.

Ship only if WIDEN holds or beats PROD on the worst of each lens.

Usage: python scripts/validate_squeeze_combo_widen.py
"""
from __future__ import annotations

import pandas as pd

from breakq.config import load_config

from validate_regime_system import cfgfor, slice_data
from validate_squeeze_fix import SPLIT, load_deep, res_of, f

pd.set_option("display.width", 320)

PROD = dict(mom_atr_min=0.4, ci_min=40.0, ci_max=50.0)
WIDEN = dict(mom_atr_min=0.4, ci_min=39.0, ci_max=50.0)


def combo3(sq):
    c = cfgfor("combo")
    c.strategies["squeeze"].update(enabled=True, **sq)
    return c


def metr(sq, data):
    return f(res_of(combo3(sq), data).metrics)


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    print("loading deep history 2019..now ...")
    data = load_deep(cfg0)

    print("\n=== full + both regimes (PROD ci40-50  vs  WIDEN ci39-50) ===")
    p1, p2 = slice_data(data, hi=SPLIT), slice_data(data, lo=SPLIT)
    for tag, d in [("full", data), ("P1 OOS", p1), ("P2", p2)]:
        a, b = metr(PROD, d), metr(WIDEN, d)
        print(f"  {tag:7} PROD  PF={a['pf']:.2f} SH={a['sh']:.2f} DD={a['dd']:5.1f}% ret={a['ret']:+.0f}%"
              f"   ->  WIDEN PF={b['pf']:.2f} SH={b['sh']:.2f} DD={b['dd']:5.1f}% ret={b['ret']:+.0f}%")

    print("\n=== drop-one-symbol (full): does WIDEN stay >= PROD everywhere? ===")
    worst = (None, 99.0, 99.0)
    for drop in list(data.keys()):
        sub = {s: df for s, df in data.items() if s != drop}
        a, b = metr(PROD, sub), metr(WIDEN, sub)
        if b["pf"] < worst[2]:
            worst = (drop, a["pf"], b["pf"])
        flag = "" if b["sh"] >= a["sh"] - 0.05 else "  <-- WIDEN worse"
        print(f"  drop {drop:9s}  PROD {a['pf']:.2f}/{a['sh']:.2f}  WIDEN {b['pf']:.2f}/{b['sh']:.2f}{flag}")
    print(f"  worst-case WIDEN drop-symbol PF = {worst[2]:.2f} (without {worst[0]}; PROD there {worst[1]:.2f})")

    print("\n=== half-year slices (PROD vs WIDEN) ===")
    bounds = [("2021H2", "2021-07-01", "2022-01-01"), ("2022H1", "2022-01-01", "2022-07-01"),
              ("2022H2", "2022-07-01", "2023-01-01"), ("2023H2", "2023-05-01", "2024-01-01"),
              ("2024H1", "2024-01-01", "2024-07-01"), ("2024H2", "2024-07-01", "2025-01-01"),
              ("2025H1", "2025-01-01", "2025-07-01"), ("2025H2", "2025-07-01", "2026-01-01"),
              ("2026H1", "2026-01-01", "2026-07-01")]
    for tag, lo, hi in bounds:
        d = slice_data(data, lo=pd.Timestamp(lo, tz="UTC"), hi=pd.Timestamp(hi, tz="UTC"))
        a, b = metr(PROD, d), metr(WIDEN, d)
        flag = "" if (pd.isna(b["sh"]) or pd.isna(a["sh"]) or b["sh"] >= a["sh"] - 0.10) else "  <-- regress"
        print(f"  {tag}  PROD PF={a['pf']:.2f}/SH={a['sh']:.2f}(n={a['n']})  "
              f"WIDEN PF={b['pf']:.2f}/SH={b['sh']:.2f}(n={b['n']}){flag}")


if __name__ == "__main__":
    main()
