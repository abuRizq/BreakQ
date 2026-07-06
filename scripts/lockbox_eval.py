#!/usr/bin/env python
"""LOCKBOX evaluation — the portfolio campaign's single-shot holdout gate.

Pre-registered in docs/portfolio-campaign/00-preregistration.md §2: the most
recent ~12 months (2025-07-01 -> present) were untouched by every screen,
tuning, sizing and certification decision. This script is run EXACTLY ONCE on
the final assembled config; its result is reported unedited, pass/fail judged
against the §3 floors. No parameter may be revisited afterwards.

Semantics: the backtest fetches from --fetch-start (so the 210-bar indicator
warm-up and any pre-boundary positions form exactly as a live account's would)
and the evaluation window opens at the lockbox boundary:
  * equity-based metrics (Sharpe/Sortino/CAGR/maxDD) on the equity curve
    restricted to >= boundary (positions open AT the boundary are legitimate
    live state — their entries used only pre-boundary data);
  * trade stats (PF/win-rate/avg-R/count) for trades ENTERED in-window;
  * FTMO compliance (daily anchors + LFI) on the windowed curve.

    python scripts/lockbox_eval.py --config config/portfolio-hybrid-live.yaml
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
BOUNDARY = "2025-07-01"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="config/portfolio-hybrid-live.yaml")
    ap.add_argument("--fetch-start", default="2025-01-01",
                    help="fetch start (warm-up + pre-boundary state formation)")
    ap.add_argument("--out", default="docs/portfolio-campaign/07-lockbox.json")
    args = ap.parse_args()

    cmd = [str(PY), "-m", "breakq", "backtest", "--config", args.config,
           "--json", "--start", args.fetch_start]
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
    out = p.stdout.strip()
    env = json.loads(out[out.index("{"):])
    if not env.get("passed"):
        print(json.dumps({"verdict": "ERROR", "feedback": env.get("feedback")}))
        return 1
    ws = Path(ROOT / env["workspace"])

    eq = pd.read_csv(ws / "machine" / "equity.csv", index_col=0,
                     parse_dates=True)["equity"].astype(float)
    eq.index = pd.to_datetime(eq.index, utc=True)
    eq = eq.sort_index()
    boundary = pd.Timestamp(BOUNDARY, tz="UTC")
    win = eq[eq.index >= boundary]
    if len(win) < 30:
        print(json.dumps({"verdict": "ERROR",
                          "error": f"only {len(win)} bars in the window"}))
        return 1

    daily = win.resample("1D").last().dropna()
    rets = daily.pct_change().dropna()
    mu, sd = rets.mean(), rets.std(ddof=0)
    downside = rets[rets < 0].std(ddof=0)
    years = (win.index[-1] - win.index[0]).days / 365.25
    sharpe = float(mu / sd * np.sqrt(365.25)) if sd > 0 else float("nan")
    sortino = (float(mu / downside * np.sqrt(365.25))
               if downside and downside > 0 else float("nan"))
    total_ret = float(win.iloc[-1] / win.iloc[0] - 1.0)
    cagr = float((1 + total_ret) ** (1 / years) - 1) if years > 0 else float("nan")
    max_dd = float((win / win.cummax() - 1.0).min())

    trades = pd.read_csv(ws / "machine" / "trades.csv")
    ts_col = next(c for c in ("entry_ts", "entry_time", "opened", "ts")
                  if c in trades.columns)
    trades[ts_col] = pd.to_datetime(trades[ts_col], utc=True)
    tw = trades[trades[ts_col] >= boundary]
    wins = tw[tw["pnl"] > 0]["pnl"].sum()
    losses = -tw[tw["pnl"] < 0]["pnl"].sum()
    pf = float(wins / losses) if losses > 0 else float("inf")
    win_rate = float((tw["pnl"] > 0).mean()) if len(tw) else float("nan")

    # FTMO compliance on the windowed curve (re-anchored to initial)
    comp_curve = 10_000.0 + (win - win.iloc[0])
    tmp = ws / "machine" / "lockbox_equity.csv"
    comp_curve.rename("equity").to_frame().to_csv(tmp)
    lock_ws = ws / "machine" / "_lockbox_ws" / "machine"
    lock_ws.mkdir(parents=True, exist_ok=True)
    comp_curve.rename("equity").to_frame().to_csv(lock_ws / "equity.csv")
    c = subprocess.run([str(PY), "scripts/compliance_report.py",
                        "--workspace", str(lock_ws.parent),
                        "--initial", "10000", "--json"],
                       capture_output=True, text=True, cwd=str(ROOT))
    comp = json.loads(c.stdout)

    floors = {
        "sharpe>=1.5": sharpe >= 1.5,
        "pf>=1.5": pf >= 1.5,
        "sortino>=2.0": sortino >= 2.0,
        "zero_daily_breaches": comp["daily_breaches_total"] == 0,
        "lfi_inside_10pct": not comp["total_breach"],
    }
    report = {
        "schema": "portfolio-campaign.lockbox/1",
        "config": args.config,
        "workspace": str(ws),
        "window": {"start": str(win.index[0]), "end": str(win.index[-1]),
                   "years": round(years, 3)},
        "equity_metrics": {"total_return_pct": round(total_ret * 100, 2),
                           "cagr_pct": round(cagr * 100, 2),
                           "sharpe": round(sharpe, 3),
                           "sortino": round(sortino, 3),
                           "max_drawdown_pct": round(max_dd * 100, 2)},
        "trade_stats_window_entries": {
            "trades": int(len(tw)), "trades_per_yr": round(len(tw) / years, 1),
            "profit_factor": (round(pf, 3) if np.isfinite(pf) else None),
            "win_rate": round(win_rate, 4) if len(tw) else None,
            "net_pnl": round(float(tw["pnl"].sum()), 2)},
        "compliance": {
            "worst_day_pct": min(d["worst_day_pct"]
                                 for d in comp["daily_by_anchor"]),
            "daily_breaches": comp["daily_breaches_total"],
            "worst_lfi_pct": comp["worst_lfi_pct"],
            "total_breach": comp["total_breach"]},
        "floors": floors,
        "note": ("a ~1-year window at ~90 trades/yr carries large sampling "
                 "noise on ratio metrics; the pre-registered rule is pass/fail "
                 "against the floors, reported unedited"),
        "verdict": "PASS" if all(floors.values()) else "FAIL",
    }
    Path(ROOT / args.out).write_text(json.dumps(report, indent=1),
                                     encoding="utf-8")
    print(json.dumps(report, indent=1))
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
