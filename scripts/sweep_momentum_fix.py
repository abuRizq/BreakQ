"""Robustness sweep for the momentum structural fix (alpha-failure directive).

Diagnosis (scripts/diagnose_momentum.py): in the modern regime gated momentum
bleeds from a LOW-EFFICIENCY entry cohort -- er 0.25-0.35 = 31% win, -0.22R,
-$8.9k -- while the genuine edge concentrates at er>=0.5 (67% win, +1.0R). The
regime gate's er_min=0.25 is too loose; it admits chop that whipsaws (88% of
trades stop out). Test the structural levers across ALL THREE mandated regimes
and select on the WORST period (anti-overfit), then confirm the production COMBO
still clears PF>1.5 / SH>1.0 on the OOS split.

Levers:
  * regime_er_min    -- efficiency floor (cut the chop cohort)
  * trend_slope_bars -- require the EMA-200 to slope with the trade (macro align)

Usage: python scripts/sweep_momentum_fix.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.backtest import Backtester
from breakq.ledger.writer import NullLedgerWriter

from validate_regime_system import cfgfor, build, slice_data
from diagnose_momentum import load_deep, row, PERIODS

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 280)

SPLIT = pd.Timestamp("2025-01-29", tz="UTC")


def run_row(c, d):
    r = Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter()).run(
        copy.deepcopy(d), c.scan.timeframe)
    return row(r)


def momo(over):
    c = cfgfor("regime_momentum")
    c.strategies["momentum"].update(over)
    return c


def combo(over):
    c = cfgfor("combo")
    c.strategies["momentum"].update(over)
    return c


def main():
    cfg0 = cfgfor("combo")
    data = load_deep(cfg0)
    pkeys = list(PERIODS)
    periods = {k: slice_data(data, lo=pd.Timestamp(lo, tz="UTC"), hi=pd.Timestamp(hi, tz="UTC"))
               for k, (lo, hi) in PERIODS.items()}
    modern = periods[pkeys[0]]            # 2023-05..2025-01-29 (the cited window / P1)
    p2 = slice_data(data, lo=SPLIT)       # 2025-01-29..now (P2 OOS)

    candidates = [{"regime_er_min": er, "trend_slope_bars": slope}
                  for er in (0.25, 0.40, 0.45, 0.50) for slope in (0, 50)]

    print("=" * 126)
    print("MOMENTUM-ISOLATED across the 3 mandated regimes  (select on WORST-period SH/PF; anti-overfit)")
    print("=" * 126)
    header = " | ".join(f"{k.split()[0]:>20}" for k in pkeys)
    print(f"  {'er':>4} {'slope':>5} | {header} |  wSH   wPF   modWR")
    best = None
    for cand in candidates:
        cells, shs, pfs = [], [], []
        for k in pkeys:
            r = run_row(momo(cand), periods[k])
            cells.append(f"n{r['n']:3d} SH{r['sh']:+5.2f} PF{r['pf']:4.2f}")
            shs.append(r["sh"]); pfs.append(r["pf"])
        wsh, wpf = min(shs), min(pfs)
        modwr = run_row(momo(cand), modern)["wr"]
        print(f"  {cand['regime_er_min']:>4.2f} {cand['trend_slope_bars']:>5} | " +
              " | ".join(cells) + f" | {wsh:+5.2f} {wpf:5.2f} {modwr:5.1f}%")
        if best is None or (wsh, wpf) > best[0]:
            best = ((wsh, wpf), cand)

    print(f"\n  >> best momentum-isolated by (worstSH, worstPF): {best[1]}  -> {best[0]}")

    print("\n" + "=" * 126)
    print("COMBO impact (production = breakout + momentum overlay): must keep PF>1.5 & SH>1.0 on BOTH P1 & P2")
    print("=" * 126)
    shortlist = [{"regime_er_min": 0.25, "trend_slope_bars": 0}, best[1]]
    seen, uniq = set(), []
    for c in shortlist:
        key = (c["regime_er_min"], c["trend_slope_bars"])
        if key not in seen:
            seen.add(key); uniq.append(c)
    for cand in uniq:
        full = run_row(combo(cand), data)
        r1, r2 = run_row(combo(cand), modern), run_row(combo(cand), p2)
        wpf, wsh = min(r1["pf"], r2["pf"]), min(r1["sh"], r2["sh"])
        tag = "BASELINE" if (cand["regime_er_min"], cand["trend_slope_bars"]) == (0.25, 0) else "FIX     "
        print(f"  [{tag} er={cand['regime_er_min']} slope={cand['trend_slope_bars']}]  "
              f"full PF={full['pf']:.2f} SH={full['sh']:.2f} ret={full['ret']:+.0f}% "
              f"DD={full['dd']:.1f}% n={full['n']} | P1 {r1['pf']:.2f}/{r1['sh']:.2f} "
              f"| P2 {r2['pf']:.2f}/{r2['sh']:.2f} | worst {wpf:.2f}/{wsh:.2f} "
              f"{'PASS' if wpf > 1.5 and wsh > 1.0 else 'FAIL'}")


if __name__ == "__main__":
    main()
