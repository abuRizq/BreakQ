"""Sweep the squeeze quality gates and select on WORST-period (anti-overfit).

The autopsy (scripts/diagnose_squeeze.py) found two clean, causal bleed cohorts:
weak release thrust (mom < ~0.5 ATR) and high choppiness (no follow-through).
This grids the two new gates and reports, for each combo, the worst of the
production OOS split (P1 2019..2025-01 / P2 2025-01..now) AND the worst of the
three independent regimes. A robust pick is monotone across the grid and clears
PF>1.5 / SH>1.0 on the worst slice -- not a single lucky cell.

Usage: python scripts/sweep_squeeze_fix.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import REGISTRY

from validate_regime_system import build, slice_data

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 320)

DEEP_START = pd.Timestamp("2019-01-01", tz="UTC")
SPLIT = pd.Timestamp("2025-01-29", tz="UTC")
PERIODS = {
    "MODERN 23-25": ("2023-05-01", "2025-01-29"),
    "BEAR 21-23":   ("2021-05-01", "2023-01-29"),
    "PREVBULL 19-21": ("2019-05-01", "2021-01-29"),
}

# grid
MOM = [0.0, 0.4, 0.6, 0.8]
CI_BANDS = {
    "off":     (0.0, 200.0),
    "<=50":    (0.0, 50.0),
    "<=46":    (0.0, 46.0),
    "38-52":   (38.0, 52.0),
    "40-50":   (40.0, 50.0),
}


def load_deep(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=20000, start=DEEP_START)
            for sym in cfg.scan.symbols}


def sq_cfg(mom_atr_min, ci_min, ci_max):
    c = load_config("config/backtest-fundamentals.yaml")
    c.strategies["breakout"]["enabled"] = False
    c.strategies["momentum"]["enabled"] = False
    c.strategies["squeeze"].update(enabled=True, mom_atr_min=mom_atr_min,
                                   ci_min=ci_min, ci_max=ci_max)
    return c


def run(c, data):
    bt = Backtester(build(c), c, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), c.scan.timeframe).metrics


def m_pf_sh_n(m):
    if not m or not m.get("trades"):
        return (float("nan"), float("nan"), 0)
    return (m["profit_factor"], m["sharpe"], m["trades"])


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    print("loading deep history 2019..now ...")
    data = load_deep(cfg0)
    full = data
    p1, p2 = slice_data(data, hi=SPLIT), slice_data(data, lo=SPLIT)
    regimes = {k: slice_data(data, lo=pd.Timestamp(a, tz="UTC"), hi=pd.Timestamp(b, tz="UTC"))
               for k, (a, b) in PERIODS.items()}

    print("\n  mom = momentum-thrust floor (ATRs); ci = choppiness band")
    print("  worstSplit = min over {P1, P2};  worst3 = min over 3 regimes\n")
    hdr = (f"  {'mom':>4} {'ci':>7} | {'fullPF/SH':>11} {'n':>4} | "
           f"{'P1 PF/SH':>10} {'P2 PF/SH':>10} | {'worstSplit':>11} | {'worst3 PF/SH':>13} | sel")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))

    results = []
    for mom in MOM:
        for cname, (cmin, cmax) in CI_BANDS.items():
            c = sq_cfg(mom, cmin, cmax)
            fpf, fsh, fn = m_pf_sh_n(run(c, full))
            p1pf, p1sh, p1n = m_pf_sh_n(run(c, p1))
            p2pf, p2sh, p2n = m_pf_sh_n(run(c, p2))
            r3 = [m_pf_sh_n(run(c, d)) for d in regimes.values()]
            wsplit_pf, wsplit_sh = min(p1pf, p2pf), min(p1sh, p2sh)
            w3_pf = min(x[0] for x in r3)
            w3_sh = min(x[1] for x in r3)
            min3_n = min(x[2] for x in r3)
            # selection: clear targets on the production split AND keep enough trades
            sel = "PASS" if (wsplit_pf > 1.5 and wsplit_sh > 1.0 and fn >= 60) else ""
            results.append(dict(mom=mom, ci=cname, fpf=fpf, fsh=fsh, fn=fn,
                                wsplit_pf=wsplit_pf, wsplit_sh=wsplit_sh,
                                w3_pf=w3_pf, w3_sh=w3_sh, min3_n=min3_n))
            print(f"  {mom:>4.1f} {cname:>7} | {fpf:>5.2f}/{fsh:>4.2f} {fn:>4} | "
                  f"{p1pf:>4.2f}/{p1sh:>4.2f} {p2pf:>4.2f}/{p2sh:>4.2f} | "
                  f"{wsplit_pf:>5.2f}/{wsplit_sh:>4.2f} | {w3_pf:>5.2f}/{w3_sh:>5.2f} (n>={min3_n}) | {sel}")

    print("\n  === candidates clearing worst-split PF>1.5 & SH>1.0 (n>=60), by worst-split SH ===")
    cands = [r for r in results if r["wsplit_pf"] > 1.5 and r["wsplit_sh"] > 1.0 and r["fn"] >= 60]
    for r in sorted(cands, key=lambda r: -r["wsplit_sh"]):
        print(f"    mom={r['mom']} ci={r['ci']:>6}  full {r['fpf']:.2f}/{r['fsh']:.2f} (n={r['fn']})  "
              f"worstSplit {r['wsplit_pf']:.2f}/{r['wsplit_sh']:.2f}  "
              f"worst3 {r['w3_pf']:.2f}/{r['w3_sh']:.2f} (n>={r['min3_n']})")
    if not cands:
        print("    NONE clear the split target at n>=60 -- relax/rethink (see worst3 column).")


if __name__ == "__main__":
    main()
