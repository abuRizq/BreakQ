"""Engine 2 — Walk-Forward Degradation Validator (the Lookahead Detector).

Overfitting and lookahead leakage share one observable signature: a strategy
that looks brilliant on the data it "knows" and collapses on data it does not.
This engine slices history into sequential folds and, for each split, evaluates
the strategy on an in-sample (IS) window and the *immediately following*,
strictly out-of-sample (OOS) window — re-running the full pipeline independently
on each so no OOS information can bleed into the IS measurement.

It then measures **Sharpe degradation** IS -> OOS and the aggregate
**Walk-Forward Efficiency** WFE = mean(OOS) / mean(IS).  A modest drop is
healthy and expected; an extreme collapse (OOS Sharpe below a hard floor, or WFE
below a minimum) flags the strategy as over-fit / leaking and hard-fails it.

Two schemes:
    anchored  IS expands from the start to the split point (production WFA).
    rolling   IS is the single fold immediately preceding each OOS fold (1:1).

(Strict, bit-level no-lookahead causality is separately enforced by the test
suite — ``test_signals.py::test_no_lookahead_for_all_strategies`` and friends;
this engine is the portfolio-level economic complement.)
"""
from __future__ import annotations

import logging

import numpy as np

from breakq.shared.config import QSIMWalkForwardConfig
from .harness import QSIMHarness
from .result import FAIL, PASS, WARN, EngineReport, skip_report

log = logging.getLogger(__name__)

ENGINE = "Walk-Forward Degradation"
KEY = "walkforward"


def _windows(n_splits: int, scheme: str) -> list:
    """Return [(is_lo, is_hi, oos_lo, oos_hi)] fractional windows."""
    n = max(2, int(n_splits))
    w = 1.0 / n
    out: list = []
    for k in range(1, n):
        oos_lo, oos_hi = k * w, (k + 1) * w
        if scheme == "rolling":
            is_lo, is_hi = (k - 1) * w, k * w
        else:  # anchored / expanding
            is_lo, is_hi = 0.0, k * w
        out.append((is_lo, is_hi, oos_lo, oos_hi))
    return out


class WalkForwardValidator:
    def __init__(self, cfg: QSIMWalkForwardConfig):
        self.cfg = cfg

    def run(self, harness: QSIMHarness, baseline=None) -> EngineReport:
        c = self.cfg
        if not c.enabled:
            return skip_report(ENGINE, KEY, "disabled in config")

        m = c.metric
        folds: list = []
        for (is_lo, is_hi, oos_lo, oos_hi) in _windows(c.n_splits, c.scheme):
            is_res = harness.evaluate(lo=is_lo, hi=is_hi, label="IS")
            oos_res = harness.evaluate(lo=oos_lo, hi=oos_hi, label="OOS")
            evaluable = (is_res.n_trades >= c.min_oos_trades
                         and oos_res.n_trades >= c.min_oos_trades)
            folds.append({
                "is_window": [round(is_lo, 3), round(is_hi, 3)],
                "oos_window": [round(oos_lo, 3), round(oos_hi, 3)],
                "is_metric": round(is_res.metric(m), 4),
                "oos_metric": round(oos_res.metric(m), 4),
                "is_trades": is_res.n_trades,
                "oos_trades": oos_res.n_trades,
                "is_pf": round(is_res.profit_factor, 3),
                "oos_pf": round(oos_res.profit_factor, 3),
                "evaluable": bool(evaluable),
            })

        usable = [f for f in folds if f["evaluable"]]
        if not usable:
            return EngineReport(
                ENGINE, KEY, WARN, 0.0,
                "no fold carried enough trades to assess degradation",
                metrics={"n_folds": len(folds), "usable_folds": 0},
                details={"folds": folds}, reasons=["all folds below min_oos_trades"],
            )

        is_vals = np.array([f["is_metric"] for f in usable], dtype=float)
        oos_vals = np.array([f["oos_metric"] for f in usable], dtype=float)
        mean_is = float(is_vals.mean())
        mean_oos = float(oos_vals.mean())
        wfe = (mean_oos / mean_is) if mean_is > 1e-9 else float("nan")

        # per-fold fractional degradation, only where IS was meaningfully positive
        degs = [(f["is_metric"] - f["oos_metric"]) / abs(f["is_metric"])
                for f in usable if abs(f["is_metric"]) > 1e-6 and f["is_metric"] > 0]
        mean_deg = float(np.mean(degs)) if degs else float("nan")
        oos_positive = int(np.sum(oos_vals > 0))

        reasons: list = []
        if mean_is <= 0:
            verdict = WARN
            reasons.append("in-sample Sharpe is non-positive on average; "
                           "the strategy is not even fit in-sample (no edge to degrade)")
        elif mean_oos < c.oos_sharpe_floor:
            verdict = FAIL
            reasons.append(
                f"out-of-sample collapse: mean OOS {m} {mean_oos:.2f} "
                f"< floor {c.oos_sharpe_floor:.2f} (WFE {wfe:.2f})"
            )
        elif np.isfinite(wfe) and wfe < c.min_wfe:
            verdict = FAIL
            reasons.append(
                f"walk-forward efficiency {wfe:.2f} < floor {c.min_wfe:.2f}: "
                f"the edge does not survive out-of-sample"
            )
        elif np.isfinite(mean_deg) and mean_deg > c.max_degradation:
            verdict = WARN
            reasons.append(
                f"high mean degradation {mean_deg*100:.0f}% IS->OOS "
                f"(WFE {wfe:.2f}); edge is real but eroding"
            )
        else:
            verdict = PASS
            reasons.append(
                f"edge persists out-of-sample: WFE {wfe:.2f}, "
                f"mean OOS {m} {mean_oos:.2f}, {oos_positive}/{len(usable)} folds positive"
            )

        score = round(max(0.0, min(1.0, wfe)) if np.isfinite(wfe) else 0.0, 4)
        # reward consistency: fraction of OOS folds that stayed positive
        consistency = oos_positive / len(usable)
        score = round(0.7 * score + 0.3 * consistency, 4)

        metrics = {
            "metric": m,
            "scheme": c.scheme,
            "n_folds": len(folds),
            "usable_folds": len(usable),
            "mean_is": round(mean_is, 4),
            "mean_oos": round(mean_oos, 4),
            "wfe": round(wfe, 4) if np.isfinite(wfe) else None,
            "mean_degradation": round(mean_deg, 4) if np.isfinite(mean_deg) else None,
            "oos_positive_folds": oos_positive,
            "oos_floor": c.oos_sharpe_floor,
            "min_wfe": c.min_wfe,
        }
        headline = (
            f"WFE {wfe:.2f}, mean OOS {m} {mean_oos:.2f} "
            f"({oos_positive}/{len(usable)} folds positive)"
            if np.isfinite(wfe) else
            f"mean OOS {m} {mean_oos:.2f} ({oos_positive}/{len(usable)} positive)"
        )
        return EngineReport(
            ENGINE, KEY, verdict, score, headline,
            metrics=metrics, details={"folds": folds}, reasons=reasons,
        )
