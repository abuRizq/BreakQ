"""Engine 3 — Leave-One-Out Cross-Validation Isolator (the Asset-Bias Shield).

A portfolio backtest can report a glorious aggregate while the entire edge is one
asset's anomalous run (a single coin's 50x year) bleeding into the headline.
Drop that asset and the "strategy" evaporates — the alpha was *hijacked*, not
*distributed*.

This engine systematically re-runs the **same** backtest N times, dropping a
different single asset each iteration, and checks two things:

    1. Robustness: the remaining (N-1)-asset book must stay profitable
       (PF >= min_remaining_pf, net-positive) no matter which asset is removed.
       If pulling any one symbol breaks the strategy, the edge is fragile.
    2. Concentration: no single asset may own more than ``max_pnl_share`` of the
       total positive PnL.  This is measured directly from the baseline trades,
       complemented by the realized drop in total return when that asset is
       removed.

A Herfindahl-style concentration index over per-asset PnL shares summarizes how
evenly the alpha is spread.
"""
from __future__ import annotations

import logging

import numpy as np

from breakq.shared.config import QSIMLeaveOneOutConfig
from .harness import QSIMHarness
from .result import FAIL, PASS, WARN, EngineReport, skip_report

log = logging.getLogger(__name__)

ENGINE = "Leave-One-Out Isolation"
KEY = "leave_one_out"


def _pf(trades) -> float:
    if not trades:
        return 0.0
    w = sum(t.pnl for t in trades if t.pnl > 0)
    l = -sum(t.pnl for t in trades if t.pnl <= 0)
    return (w / l) if l > 0 else float("inf")


class LeaveOneOutIsolator:
    def __init__(self, cfg: QSIMLeaveOneOutConfig):
        self.cfg = cfg

    def run(self, harness: QSIMHarness, baseline) -> EngineReport:
        c = self.cfg
        if not c.enabled:
            return skip_report(ENGINE, KEY, "disabled in config")

        symbols = harness.symbols()
        if len(symbols) < 3:
            return skip_report(ENGINE, KEY,
                               f"universe too small ({len(symbols)}) for leave-one-out")

        base_pnl = sum(t.pnl for t in baseline.trades)
        base_ret = baseline.total_return

        # per-asset standalone PnL contribution (from the baseline run)
        by_sym = baseline.trades_by_symbol()
        contrib = {s: round(sum(t.pnl for t in by_sym.get(s, [])), 2) for s in symbols}
        total_pos = sum(p for p in contrib.values() if p > 0)
        shares = {s: (max(0.0, p) / total_pos if total_pos > 0 else 0.0)
                  for s, p in contrib.items()}
        herfindahl = round(float(sum(v ** 2 for v in shares.values())), 4)
        top_sym = max(shares, key=shares.get) if shares else None
        top_share = round(shares.get(top_sym, 0.0), 4) if top_sym else 0.0

        # drop-one re-runs through the full pipeline
        folds: list = []
        broke_when_dropped: list = []
        for s in symbols:
            remaining = [x for x in symbols if x != s]
            res = harness.evaluate(symbols=remaining, label=f"drop-{s}")
            pf = res.profit_factor
            still_ok = (res.total_return > 0 and pf >= c.min_remaining_pf)
            folds.append({
                "dropped": s,
                "standalone_pnl": contrib[s],
                "pnl_share": round(shares[s], 4),
                "remaining_return": round(res.total_return, 4),
                "remaining_sharpe": round(res.sharpe, 4),
                "remaining_pf": round(pf, 3) if np.isfinite(pf) else None,
                "remaining_trades": res.n_trades,
                "return_drop": round(base_ret - res.total_return, 4),
                "still_profitable": bool(still_ok),
            })
            if not still_ok:
                broke_when_dropped.append(s)

        reasons: list = []
        verdict = PASS

        if c.require_profitable_without_any and broke_when_dropped:
            verdict = FAIL
            reasons.append(
                "alpha hijacked: dropping "
                + ", ".join(broke_when_dropped)
                + f" leaves the book unprofitable (PF < {c.min_remaining_pf:g} or net-negative)"
            )

        if top_share > c.max_pnl_share:
            verdict = FAIL if verdict == FAIL else WARN
            reasons.append(
                f"concentration: {top_sym} owns {top_share*100:.0f}% of total positive PnL "
                f"(> {c.max_pnl_share*100:.0f}% cap)"
            )

        if verdict == PASS:
            reasons.append(
                f"alpha distributed: profitable without any single asset; "
                f"top contributor {top_sym} = {top_share*100:.0f}% of PnL, "
                f"Herfindahl {herfindahl:.2f}"
            )

        # Score: spread (1 - concentration vs cap) blended with drop-one survival.
        survive_rate = float(np.mean([f["still_profitable"] for f in folds])) if folds else 0.0
        spread_score = max(0.0, 1.0 - top_share / max(c.max_pnl_share, 1e-9)) if top_share else 1.0
        spread_score = min(1.0, spread_score)
        score = round(0.6 * survive_rate + 0.4 * spread_score, 4)

        worst = min(folds, key=lambda f: f["remaining_return"]) if folds else None
        metrics = {
            "n_assets": len(symbols),
            "baseline_return": round(base_ret, 4),
            "baseline_pnl": round(base_pnl, 2),
            "top_contributor": top_sym,
            "top_pnl_share": top_share,
            "herfindahl": herfindahl,
            "max_pnl_share_cap": c.max_pnl_share,
            "survive_rate": round(survive_rate, 4),
            "broke_when_dropped": broke_when_dropped,
            "worst_drop_asset": worst["dropped"] if worst else None,
            "worst_remaining_return": worst["remaining_return"] if worst else None,
        }
        headline = (
            f"top asset {top_sym} = {top_share*100:.0f}% of PnL, "
            f"Herfindahl {herfindahl:.2f}, "
            + (f"breaks on dropping {', '.join(broke_when_dropped)}"
               if broke_when_dropped else "survives every drop-one")
        )
        return EngineReport(
            ENGINE, KEY, verdict, score, headline,
            metrics=metrics,
            details={"contributions": contrib, "shares": shares, "folds": folds},
            reasons=reasons,
        )
