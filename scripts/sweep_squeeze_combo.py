"""Sweep the squeeze quality gates INSIDE the live production combo.

The gap this fills: sweep_squeeze_fix.py only sweeps squeeze STANDALONE, where the
held-out regime P2 carries 5-9 trades -- its worst-period Sharpe is statistical
noise and cannot pick a robust band. validate_squeeze_fix.py tests squeeze as an
overlay but only at the single production point (mom0.4, ci40-50). Neither answers
the real question: where is the COMBO-optimal squeeze band? The combo (~700 trades)
has a statistically meaningful worst-period, so we sweep the gates with breakout +
regime-momentum live and judge on the combo, not the thin standalone.

The autopsy (diagnose_squeeze.py) found the winning choppiness bucket is 38-50, but
production conservatively set ci_min=40 -- leaving the 38-40 slice untested in the
combo. This sweep tests whether widening it is robustly accretive.

Selection (anti-overfit): keep combo worst-period PF>1.5 / SH>1.0 (the production
gate), require combo full SH >= production AND DD no worse, AND the squeeze leg must
stay accretive (pnl>0, avgR>0). A robust pick improves on a neighbourhood, not one
lucky cell.

Usage: python scripts/sweep_squeeze_combo.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.config import load_config

from validate_regime_system import cfgfor, slice_data
from validate_squeeze_fix import DEEP_START, SPLIT, load_deep, res_of, f

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 320)

# production point is mom0.4, ci40-50. Probe the lower-band slice the autopsy
# flagged (38-40) plus mom-floor / upper-band neighbours.
VARIANTS = {
    "PROD mom0.4 ci40-50": dict(mom_atr_min=0.4, ci_min=40.0, ci_max=50.0),
    "ci39-50":             dict(mom_atr_min=0.4, ci_min=39.0, ci_max=50.0),
    "ci38-50":             dict(mom_atr_min=0.4, ci_min=38.0, ci_max=50.0),
    "ci38-52":             dict(mom_atr_min=0.4, ci_min=38.0, ci_max=52.0),
    "ci40-52":             dict(mom_atr_min=0.4, ci_min=40.0, ci_max=52.0),
    "mom0.3 ci38-50":      dict(mom_atr_min=0.3, ci_min=38.0, ci_max=50.0),
    "mom0.5 ci40-50":      dict(mom_atr_min=0.5, ci_min=40.0, ci_max=50.0),
}


def combo3(**sq):
    c = cfgfor("combo")
    c.strategies["squeeze"].update(enabled=True, **sq)
    return c


def squeeze_leg(res):
    ts = [t for t in res.trades if t.strategy == "squeeze"]
    if not ts:
        return dict(n=0, wr=float("nan"), ar=float("nan"), pnl=0.0)
    n = len(ts)
    return dict(n=n, wr=sum(1 for t in ts if t.pnl > 0) / n * 100,
                ar=sum(t.r_multiple for t in ts) / n, pnl=sum(t.pnl for t in ts))


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    print("loading deep history 2019..now ...")
    data = load_deep(cfg0)
    p1, p2 = slice_data(data, hi=SPLIT), slice_data(data, lo=SPLIT)

    print("\n  combo = breakout + regime-momentum + squeeze(variant); judged on the COMBO.")
    print("  worst = min over {P1 2019..2025-01, P2 2025-01..now}.  sqLeg = squeeze trades only.\n")
    hdr = (f"  {'variant':20} | {'full PF/SH':>11} {'DD%':>6} {'ret%':>6} {'n':>4} | "
           f"{'worst PF/SH':>12} {'sel':>4} | {'sqLeg n/win%/avgR/pnl':>26}")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))

    prod = None
    for label, sq in VARIANTS.items():
        res = res_of(combo3(**sq), data)
        full = f(res.metrics)
        m1, m2 = f(res_of(combo3(**sq), p1).metrics), f(res_of(combo3(**sq), p2).metrics)
        wpf, wsh = min(m1["pf"], m2["pf"]), min(m1["sh"], m2["sh"])
        leg = squeeze_leg(res)
        rec = dict(label=label, full=full, wpf=wpf, wsh=wsh, leg=leg)
        if prod is None:
            prod = rec
        sel = "PASS" if wpf > 1.5 and wsh > 1.0 else ""
        # accretion vs production point
        better = (full["sh"] >= prod["full"]["sh"] and full["dd"] >= prod["full"]["dd"]
                  and leg["pnl"] > 0 and leg["ar"] > 0 and wpf > 1.5 and wsh > 1.0)
        mark = " <== accretive" if better and label != "PROD mom0.4 ci40-50" else ""
        print(f"  {label:20} | {full['pf']:>5.2f}/{full['sh']:>4.2f} {full['dd']:>6.1f} "
              f"{full['ret']:>+6.0f} {full['n']:>4} | {wpf:>5.2f}/{wsh:>5.2f} {sel:>4} | "
              f"{leg['n']:>4} {leg['wr']:>5.1f}% {leg['ar']:>+5.2f} {leg['pnl']:>+8.0f}{mark}")

    print("\n  accretion rule: combo full SH >= PROD AND DD no worse AND squeeze leg "
          "pnl>0/avgR>0 AND worst-period PF>1.5/SH>1.0")


if __name__ == "__main__":
    main()
