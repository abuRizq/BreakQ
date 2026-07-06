#!/usr/bin/env python
"""FTMO compliance report — the campaign's day-anchored daily-loss analyzer.

Reads one or more run workspaces' ``machine/equity.csv`` (bar-level equity),
optionally sums them into a joint portfolio curve (multi-process books share
one account), and evaluates the 2-Step Swing compliance spec from
docs/portfolio-campaign/02-ftmo-rulebook.md:

  * DAILY line: for each day (anchored at each of --anchors hour offsets from
    UTC, covering 00:00 CE(S)T winter/summer and the venue server clock), the
    day's worst intraday equity must stay above (day-open equity − daily_line
    × initial).
  * TOTAL line: equity must never fall more than total_line below initial.
  * Both are also evaluated from WORST-START anchors: the account (re)starting
    at each of the N worst historical equity peaks (loss lines re-anchored).

The curves can be linearly rescaled around initial equity with --scale
(equity moves are proportional to risk_per_trade at fixed structure), which is
what the Phase-3 sizing frontier sweeps.

    python scripts/compliance_report.py --workspace runs/<id> --initial 10000
    python scripts/compliance_report.py --workspace runs/A --workspace runs/B \
        --scale 1.15 --json

Exit code 0 = zero breaches at every anchor incl. worst starts, else 1.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd


def load_curve(workspace: Path) -> pd.Series:
    path = workspace / "machine" / "equity.csv"
    df = pd.read_csv(path, index_col=0, parse_dates=True)
    s = df["equity"].astype(float)
    s.index = pd.to_datetime(s.index, utc=True)
    return s.sort_index()


def joint_curve(curves: list[pd.Series], initial: float) -> pd.Series:
    """Sum of per-book PnL over one shared account (books start flat)."""
    pnl = None
    for c in curves:
        p = (c - c.iloc[0]).astype(float)
        pnl = p if pnl is None else pnl.add(p, fill_value=None)
    # books on different bar grids: forward-fill each onto the union index
    if pnl.isna().any():
        aligned = [ (c - c.iloc[0]).reindex(pnl.index).ffill().fillna(0.0)
                    for c in curves ]
        pnl = sum(aligned)
    return initial + pnl


def day_report(eq: pd.Series, initial: float, daily_line: float,
               total_line: float, anchor_h: int) -> dict:
    shifted = eq.copy()
    shifted.index = shifted.index + pd.Timedelta(hours=anchor_h)
    day = shifted.index.normalize()
    g = shifted.groupby(day)
    day_open = g.first()
    day_min = g.min()
    # Harvest-aware basis: FTMO's floor is daily_line x INITIAL dollars below
    # the day-open balance, and payouts keep a funded account near initial —
    # so the loss is measured as a fraction of DAY-OPEN equity. Above initial
    # this equals the real rule under harvesting; below initial it is
    # CONSERVATIVE (a tighter floor than FTMO's fixed dollar line).
    daily_loss = (day_min - day_open) / day_open
    worst = daily_loss.sort_values().head(10)
    breaches = int((daily_loss <= -daily_line).sum())
    # FIXED-DOLLAR basis: FTMO's daily line is daily_line x INITIAL dollars.
    # On a harvested account (equity ~ initial) this equals the day-open basis;
    # on a compounding (no-harvest / cushion-scaled) curve it is the REAL rule.
    daily_dollars = (day_min - day_open) / initial
    return {
        "anchor_utc_plus_h": anchor_h,
        "worst_day_pct": round(float(daily_loss.min()) * 100.0, 3),
        "breach_days": breaches,
        "worst_day_pct_of_initial": round(float(daily_dollars.min()) * 100.0, 3),
        "breach_days_dollar": int((daily_dollars <= -daily_line).sum()),
        "days": int(len(daily_loss)),
        "worst_10": {str(k.date()): round(float(v) * 100.0, 3)
                     for k, v in worst.items()},
    }


def worst_start_stress(eq: pd.Series, initial: float, daily_line: float,
                       total_line: float, anchors: list[int],
                       n_starts: int = 3) -> list[dict]:
    """Re-anchor the account at the N worst historical peaks (deepest
    subsequent drawdown) and re-evaluate both lines from there."""
    run_max = eq.cummax()
    dd = eq / run_max - 1.0
    # candidate starts: the peak preceding each of the deepest troughs
    troughs = dd.nsmallest(50).index
    starts: list[pd.Timestamp] = []
    for t in troughs:
        peak_val = run_max.loc[t]
        seg = eq.loc[:t]
        peak_ts = seg[seg >= peak_val].index[-1]
        if all(abs((peak_ts - s).days) > 90 for s in starts):
            starts.append(peak_ts)
        if len(starts) >= n_starts:
            break
    out = []
    for s0 in starts:
        seg = eq.loc[s0:]
        scale = initial / float(seg.iloc[0])
        seg = seg * scale                       # fresh account at `initial`
        lfi = (seg / initial - 1.0)
        rep = {
            "start": str(s0),
            "worst_lfi_pct": round(float(lfi.min()) * 100.0, 3),
            "total_breach": bool((lfi <= -total_line).any()),
            "daily": [day_report(seg, initial, daily_line, total_line, h)
                      for h in anchors],
        }
        rep["daily_breaches"] = int(sum(d["breach_days"] for d in rep["daily"]))
        out.append(rep)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workspace", action="append", required=True)
    ap.add_argument("--initial", type=float, default=10_000.0)
    ap.add_argument("--scale", type=float, default=1.0,
                    help="linear PnL rescale around initial (sizing frontier)")
    ap.add_argument("--daily-line", type=float, default=0.05)
    ap.add_argument("--total-line", type=float, default=0.10)
    ap.add_argument("--anchors", default="0,1,2,3")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    anchors = [int(a) for a in args.anchors.split(",")]

    curves = [load_curve(Path(w)) for w in args.workspace]
    eq = curves[0] if len(curves) == 1 else joint_curve(curves, args.initial)
    if len(curves) == 1 and abs(float(eq.iloc[0]) - args.initial) > 1e-6:
        eq = args.initial + (eq - eq.iloc[0])
    if args.scale != 1.0:
        eq = args.initial + (eq - args.initial) * args.scale

    lfi = eq / args.initial - 1.0
    daily = [day_report(eq, args.initial, args.daily_line, args.total_line, h)
             for h in anchors]
    stresses = worst_start_stress(eq, args.initial, args.daily_line,
                                  args.total_line, anchors)
    report = {
        "workspaces": args.workspace,
        "scale": args.scale,
        "initial": args.initial,
        "final_equity": round(float(eq.iloc[-1]), 2),
        "worst_lfi_pct": round(float(lfi.min()) * 100.0, 3),
        "total_breach": bool((lfi <= -args.total_line).any()),
        "max_drawdown_pct": round(float((eq / eq.cummax() - 1.0).min()) * 100.0, 3),
        "daily_by_anchor": daily,
        "daily_breaches_total": int(sum(d["breach_days"] for d in daily)),
        "daily_breaches_dollar_total": int(sum(d["breach_days_dollar"]
                                               for d in daily)),
        "worst_start_stresses": stresses,
    }
    ok = (report["daily_breaches_total"] == 0
          and report["daily_breaches_dollar_total"] == 0
          and not report["total_breach"]
          and all(s["daily_breaches"] == 0 and not s["total_breach"]
                  for s in stresses))
    report["compliant"] = ok

    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print(f"scale {args.scale}: worst day "
              f"{min(d['worst_day_pct'] for d in daily)}% | breaches "
              f"{report['daily_breaches_total']} | worst LFI "
              f"{report['worst_lfi_pct']}% | maxDD {report['max_drawdown_pct']}% "
              f"| compliant {ok}")
        for d in daily:
            print(f"  anchor UTC+{d['anchor_utc_plus_h']}: worst "
                  f"{d['worst_day_pct']}% breaches {d['breach_days']}")
        for s in stresses:
            print(f"  worst-start {s['start'][:10]}: LFI {s['worst_lfi_pct']}% "
                  f"daily-breaches {s['daily_breaches']} "
                  f"total-breach {s['total_breach']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
