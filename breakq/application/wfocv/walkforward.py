"""Engine 1 — Overlapping Walk-Forward Optimizer (the Temporal Validator).

The single most common way a backtest lies is by being graded on the very data
it was shaped around.  This engine slices real history into **overlapping,
rolling (or expanding) train→OOS folds** — by default a 24-month train, a
6-month strictly-out-of-sample test, advanced 6 months per fold — and re-runs the
production pipeline cold on each side of every fold (no warm state crosses the
boundary, so the OOS measurement is honest).

A strategy passes only if it **maintains positive expectancy and avoids
structural degradation across sequential, unseen market phases**:

    * positive OOS expectancy — a sufficient share of OOS folds are net-positive
      with mean R above the floor;
    * no collapse — mean OOS metric clears its hard floor;
    * efficiency — walk-forward efficiency WFE = mean(OOS)/mean(IS) ≥ floor.

The per-fold IS-vs-OOS matrix it returns feeds the tear-sheet's *equity-curve
degradation matrix*.
"""
from __future__ import annotations

import logging

import numpy as np

from breakq.shared.config import WFOCVWalkForwardConfig
from .harness import WFOCVHarness
from .result import FAIL, PASS, WARN, EngineReport, skip_report
from .windows import span_months, walk_forward_windows

log = logging.getLogger(__name__)

ENGINE = "Overlapping Walk-Forward"
KEY = "walkforward"


class OverlappingWalkForward:
    def __init__(self, cfg: WFOCVWalkForwardConfig):
        self.cfg = cfg

    def run(self, harness: WFOCVHarness) -> EngineReport:
        c = self.cfg
        if not c.enabled:
            return skip_report(ENGINE, KEY, "disabled in config")

        train_m, test_m, step_m = self._fit_windows(harness)
        windows = walk_forward_windows(
            harness.t_min, harness.t_max, train_m, test_m, step_m, scheme=c.scheme)
        if not windows:
            return skip_report(ENGINE, KEY, "history too short for even one walk-forward fold")

        m = c.metric
        folds: list = []
        for w in windows:
            is_res = harness.evaluate(start=w.train_start, end=w.train_end, label=f"IS{w.index}")
            oos_res = harness.evaluate(start=w.test_start, end=w.test_end, label=f"OOS{w.index}")
            evaluable = oos_res.n_trades >= c.min_oos_trades
            folds.append({
                **w.as_dict(),
                "is_metric": round(is_res.metric(m), 4),
                "oos_metric": round(oos_res.metric(m), 4),
                "is_trades": is_res.n_trades,
                "oos_trades": oos_res.n_trades,
                "is_return": round(is_res.total_return, 4),
                "oos_return": round(oos_res.total_return, 4),
                "oos_avg_r": round(oos_res.metric("avg_r"), 4),
                "oos_pf": round(oos_res.profit_factor, 3),
                "oos_max_dd": round(oos_res.max_drawdown, 4),
                "evaluable": bool(evaluable),
            })

        usable = [f for f in folds if f["evaluable"]]
        if not usable:
            return EngineReport(
                ENGINE, KEY, WARN, 0.0,
                f"no OOS fold reached {c.min_oos_trades} trades (history too thin)",
                metrics={"n_folds": len(folds), "usable_folds": 0,
                         "scheme": c.scheme, "train_months": train_m, "test_months": test_m},
                details={"folds": folds}, reasons=["all OOS folds below min_oos_trades"],
            )

        is_vals = np.array([f["is_metric"] for f in usable], dtype=float)
        oos_vals = np.array([f["oos_metric"] for f in usable], dtype=float)
        oos_r = np.array([f["oos_avg_r"] for f in usable], dtype=float)
        oos_ret = np.array([f["oos_return"] for f in usable], dtype=float)

        mean_is = float(is_vals.mean())
        mean_oos = float(oos_vals.mean())
        wfe = (mean_oos / mean_is) if mean_is > 1e-9 else float("nan")
        positive_fraction = float(np.mean(oos_ret > 0))
        mean_oos_expectancy = float(oos_r.mean())
        degs = [(f["is_metric"] - f["oos_metric"]) / abs(f["is_metric"])
                for f in usable if f["is_metric"] > 1e-6]
        mean_deg = float(np.mean(degs)) if degs else float("nan")

        # The three OOS hard floors are ABSOLUTE requirements on the out-of-sample
        # economics and must be checked first: a strategy that is unprofitable
        # out-of-sample fails regardless of its in-sample edge.  Only once the OOS
        # floors are cleared does a non-positive in-sample edge become the
        # (ambiguous) "WFE is undefined" WARN — otherwise a strategy that loses
        # money both in- AND out-of-sample would short-circuit to a lenient WARN
        # because mean_is <= 0 was tested before the OOS-collapse FAIL.
        wfe_note = f" (WFE {wfe:.2f})" if np.isfinite(wfe) else ""
        reasons: list = []
        if mean_oos < c.oos_sharpe_floor:
            verdict = FAIL
            reasons.append(f"out-of-sample collapse: mean OOS {m} {mean_oos:.2f} "
                           f"< floor {c.oos_sharpe_floor:.2f}{wfe_note}")
        elif mean_oos_expectancy <= c.min_oos_expectancy:
            verdict = FAIL
            reasons.append(f"OOS expectancy non-positive: mean OOS avg-R {mean_oos_expectancy:+.3f} "
                           f"<= {c.min_oos_expectancy:.3f}")
        elif positive_fraction < c.min_positive_fraction:
            verdict = FAIL
            reasons.append(f"inconsistent across phases: only {positive_fraction*100:.0f}% of OOS "
                           f"folds net-positive (< {c.min_positive_fraction*100:.0f}% floor)")
        elif mean_is <= 0:
            verdict = WARN
            reasons.append("OOS clears its floors but the in-sample edge is non-positive on "
                           "average - walk-forward efficiency is undefined (the config is not "
                           "even fit in-sample, so the OOS profit cannot be credited to it)")
        elif np.isfinite(wfe) and wfe < c.min_wfe:
            verdict = FAIL
            reasons.append(f"walk-forward efficiency {wfe:.2f} < floor {c.min_wfe:.2f}: "
                           f"the edge does not survive out-of-sample")
        elif np.isfinite(mean_deg) and mean_deg > c.max_degradation:
            verdict = WARN
            reasons.append(f"high mean degradation {mean_deg*100:.0f}% IS->OOS "
                           f"(WFE {wfe:.2f}); edge is real but eroding")
        else:
            verdict = PASS
            reasons.append(f"edge persists across {len(usable)} sequential OOS phases: WFE "
                           f"{wfe:.2f}, mean OOS {m} {mean_oos:.2f}, "
                           f"{positive_fraction*100:.0f}% folds positive, "
                           f"expectancy {mean_oos_expectancy:+.3f}R")

        wfe_score = max(0.0, min(1.0, wfe)) if np.isfinite(wfe) else 0.0
        score = round(0.5 * wfe_score + 0.5 * positive_fraction, 4)

        metrics = {
            "metric": m,
            "scheme": c.scheme,
            "train_months": train_m,
            "test_months": test_m,
            "step_months": step_m,
            "n_folds": len(folds),
            "usable_folds": len(usable),
            "mean_is": round(mean_is, 4),
            "mean_oos": round(mean_oos, 4),
            "wfe": round(wfe, 4) if np.isfinite(wfe) else None,
            "oos_positive_fraction": round(positive_fraction, 4),
            "mean_oos_expectancy": round(mean_oos_expectancy, 4),
            "mean_degradation": round(mean_deg, 4) if np.isfinite(mean_deg) else None,
            "adapted": metrics_adapted(c, train_m, test_m),
        }
        headline = (
            f"{len(usable)} OOS folds | WFE {wfe:.2f} | "
            f"{positive_fraction*100:.0f}% positive | expectancy {mean_oos_expectancy:+.2f}R"
            if np.isfinite(wfe) else
            f"{len(usable)} OOS folds | mean OOS {m} {mean_oos:.2f} | "
            f"{positive_fraction*100:.0f}% positive"
        )
        return EngineReport(
            ENGINE, KEY, verdict, score, headline,
            metrics=metrics, details={"folds": folds}, reasons=reasons,
        )

    def _fit_windows(self, harness: WFOCVHarness) -> tuple[float, float, float]:
        """Honor the configured 24/6/6 months when the history allows; otherwise
        shrink the windows proportionally so at least one OOS fold still fits the
        real data (logged).  Keeps the engine usable on any history length."""
        c = self.cfg
        avail = span_months(harness.t_min, harness.t_max)
        needed = c.train_months + c.test_months  # one train + one OOS at minimum
        if avail >= needed * 1.05:
            return c.train_months, c.test_months, c.step_months
        # Proportionally rescale so train + test ≈ 90% of available history,
        # preserving the train:test:step ratios; floor the OOS at ~1 month.
        ratio = (avail * 0.9) / needed if needed > 0 else 1.0
        train_m = max(2.0, c.train_months * ratio)
        test_m = max(1.0, c.test_months * ratio)
        step_m = max(1.0, c.step_months * ratio)
        log.info("wfocv/walkforward: history %.1f mo < %.1f mo target; adapted windows to "
                 "train=%.1f/test=%.1f/step=%.1f mo", avail, needed, train_m, test_m, step_m)
        return train_m, test_m, step_m


def metrics_adapted(c: WFOCVWalkForwardConfig, train_m: float, test_m: float) -> bool:
    return not (abs(train_m - c.train_months) < 1e-6 and abs(test_m - c.test_months) < 1e-6)
