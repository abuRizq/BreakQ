"""Finalize the momentum efficiency-floor fix: pick the floor on the return/quality
trade-off and PROVE it fixes the whipsaw mechanism (stop-out rate), not just the
trade count.

Usage: python scripts/verify_momentum_fix.py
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


def run(c, d):
    return Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter()).run(
        copy.deepcopy(d), c.scan.timeframe)


def cmb(er):
    c = cfgfor("combo"); c.strategies["momentum"]["regime_er_min"] = er; return c


def mom(er):
    c = cfgfor("regime_momentum"); c.strategies["momentum"]["regime_er_min"] = er; return c


def stop_rate(res):
    t = res.trades
    if not t:
        return float("nan"), 0
    n_stop = sum(1 for x in t if x.reason == "stop")
    return n_stop / len(t) * 100, len(t)


def main():
    data = load_deep(cfgfor("combo"))
    pk = list(PERIODS)
    modern = slice_data(data, lo=pd.Timestamp(PERIODS[pk[0]][0], tz="UTC"),
                        hi=pd.Timestamp(PERIODS[pk[0]][1], tz="UTC"))
    p2 = slice_data(data, lo=SPLIT)

    print("COMBO (production) on full 2019-2026 + OOS split, by efficiency floor:")
    print(f"  {'er':>4} | {'full PF/SH/ret/DD/n':>34} | {'P1 PF/SH':>12} | {'P2 PF/SH':>12} | worst   pass")
    for er in (0.25, 0.40, 0.45, 0.50):
        f = row(run(cmb(er), data)); r1 = row(run(cmb(er), modern)); r2 = row(run(cmb(er), p2))
        wpf, wsh = min(r1["pf"], r2["pf"]), min(r1["sh"], r2["sh"])
        print(f"  {er:>4.2f} | PF{f['pf']:.2f} SH{f['sh']:.2f} {f['ret']:+6.0f}% "
              f"{f['dd']:5.1f}% n{f['n']:3d} | {r1['pf']:.2f}/{r1['sh']:.2f}  | "
              f"{r2['pf']:.2f}/{r2['sh']:.2f}  | {wpf:.2f}/{wsh:.2f} "
              f"{'PASS' if wpf > 1.5 and wsh > 1.0 else 'FAIL'}")

    print("\nMOMENTUM-ISOLATED on the MODERN regime -- whipsaw mechanism (stop-out rate):")
    print(f"  {'er':>4} | {'n':>4} {'WR':>6} {'PF':>5} {'SH':>6} {'ret':>8} | stop-out%")
    for er in (0.25, 0.40, 0.45, 0.50):
        res = run(mom(er), modern)
        r = row(res); sr, n = stop_rate(res)
        print(f"  {er:>4.2f} | {r['n']:>4} {r['wr']:>5.1f}% {r['pf']:>5.2f} "
              f"{r['sh']:>+6.2f} {r['ret']:>+7.1f}% | {sr:>5.0f}%")


if __name__ == "__main__":
    main()
