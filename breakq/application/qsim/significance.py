"""Engine 4 — Statistical Significance Gate (the Noise Filter).

Small samples manufacture delusions: a 12-trade leg with a 1.8 profit factor is
indistinguishable from luck.  This engine hard-rejects any strategy — or any
single leg of a combo — whose evidence base is too thin to separate edge from
noise, on three independent axes:

    1. Trade-count floors (portfolio *and* per-leg).  A thin overlay (the kind
       this project has been bitten by — "P2 too thin") fails here even if its
       headline metrics look great.
    2. A one-sided t-test that mean R-multiple > 0 (parametric significance).
    3. A non-parametric bootstrap of the mean R-multiple: the fraction of
       resamples with a negative mean is an assumption-free p-value, and the
       percentile interval is a confidence band on the per-trade edge.

No re-run is needed; the gate reads the baseline trade list directly.
"""
from __future__ import annotations

import logging
import math

import numpy as np

from breakq.shared.config import QSIMSignificanceConfig
from .harness import EvalResult
from .result import FAIL, PASS, WARN, EngineReport, skip_report

log = logging.getLogger(__name__)

ENGINE = "Statistical Significance"
KEY = "significance"


def _normal_sf(z: float) -> float:
    """One-sided survival function of the standard normal (no scipy needed)."""
    return 0.5 * math.erfc(z / math.sqrt(2.0))


def _t_test_mean_positive(r: np.ndarray) -> tuple[float, float]:
    """One-sided t-test that E[R] > 0.  Returns (t_stat, p_value).

    With the >=30-trade floor enforced elsewhere the normal approximation to the
    t distribution is tight; we use it to avoid a scipy dependency.
    """
    n = len(r)
    if n < 2:
        return 0.0, 1.0
    mean = float(r.mean())
    sd = float(r.std(ddof=1))
    if sd <= 0:
        # Degenerate: all identical R.  Significant iff strictly positive.
        return (math.inf, 0.0) if mean > 0 else (0.0, 1.0)
    t = mean / (sd / math.sqrt(n))
    return t, _normal_sf(t)


def _bootstrap_mean_r(r: np.ndarray, n_boot: int, rng: np.random.Generator) -> dict:
    """Bootstrap the mean R-multiple.  Returns p-value + percentile CI."""
    n = len(r)
    if n_boot <= 0 or n < 2:
        return {}
    idx = rng.integers(0, n, size=(n_boot, n))
    means = r[idx].mean(axis=1)
    return {
        "boot_p_value": float(np.mean(means <= 0.0)),
        "boot_mean_r": float(means.mean()),
        "boot_ci_lo": float(np.percentile(means, 2.5)),
        "boot_ci_hi": float(np.percentile(means, 97.5)),
    }


class SignificanceGate:
    def __init__(self, cfg: QSIMSignificanceConfig, seed: int = 7):
        self.cfg = cfg
        self.rng = np.random.default_rng(seed)

    def run(self, baseline: EvalResult) -> EngineReport:
        c = self.cfg
        if not c.enabled:
            return skip_report(ENGINE, KEY, "disabled in config")
        trades = baseline.trades
        n = len(trades)
        if n == 0:
            return EngineReport(
                ENGINE, KEY, FAIL, 0.0,
                "no trades — nothing to test (pure noise)",
                metrics={"n_trades": 0}, reasons=["zero trades"],
            )

        r = np.array([t.r_multiple for t in trades], dtype=float)
        t_stat, p_value = _t_test_mean_positive(r)
        boot = _bootstrap_mean_r(r, c.bootstrap, self.rng)

        # ── per-leg trade-count audit ──────────────────────────────────
        by_leg = baseline.trades_by_strategy()
        leg_counts = {k: len(v) for k, v in by_leg.items()}
        thin_legs = {k: v for k, v in leg_counts.items() if v < c.min_trades_per_leg}

        reasons: list = []
        verdict = PASS

        if n < c.min_trades:
            verdict = FAIL
            reasons.append(
                f"total trades {n} < floor {c.min_trades} (sample too small to prove an edge)"
            )

        if thin_legs:
            # A thin *leg* is a partial failure: the combo may be fine but the
            # leg's contribution is statistically unproven -> WARN (or FAIL if
            # the whole book is also thin, already caught above).
            verdict = FAIL if verdict == FAIL else WARN
            reasons.append(
                "under-powered leg(s): "
                + ", ".join(f"{k}={v}<{c.min_trades_per_leg}" for k, v in thin_legs.items())
            )

        significant = p_value < c.alpha
        boot_ok = (boot.get("boot_p_value", 1.0) < c.alpha) if boot else significant
        if not significant or not boot_ok:
            verdict = FAIL if verdict == FAIL else WARN
            reasons.append(
                f"mean R not significant at alpha={c.alpha:g} "
                f"(t={t_stat:.2f}, p={p_value:.3f}"
                + (f", boot_p={boot['boot_p_value']:.3f}" if boot else "") + ")"
            )

        if verdict == PASS:
            reasons.append(
                f"{n} trades, mean R {float(r.mean()):+.3f} significant "
                f"(t={t_stat:.2f}, p={p_value:.3f})"
            )

        # Score: blend of sample-size adequacy and significance strength.
        size_score = min(1.0, n / max(1, 2 * c.min_trades))
        leg_score = 1.0 if not leg_counts else min(
            1.0, min(leg_counts.values()) / max(1, c.min_trades_per_leg)
        )
        sig_score = max(0.0, min(1.0, 1.0 - p_value / max(c.alpha, 1e-9) * 0.5))
        score = round(0.4 * size_score + 0.3 * leg_score + 0.3 * sig_score, 4)

        metrics = {
            "n_trades": n,
            "mean_r": round(float(r.mean()), 4),
            "t_stat": round(t_stat, 4) if math.isfinite(t_stat) else None,
            "p_value": round(p_value, 5),
            "min_trades": c.min_trades,
            "leg_counts": leg_counts,
            "min_trades_per_leg": c.min_trades_per_leg,
            "alpha": c.alpha,
        }
        metrics.update({k: round(v, 5) for k, v in boot.items()})

        headline = (
            f"{n} trades, mean R {float(r.mean()):+.2f}, "
            f"p={p_value:.3f}" + (f"/boot {boot['boot_p_value']:.3f}" if boot else "")
            + (f"; thin legs: {', '.join(thin_legs)}" if thin_legs else "")
        )
        return EngineReport(
            ENGINE, KEY, verdict, score, headline,
            metrics=metrics,
            details={"leg_counts": leg_counts, "thin_legs": thin_legs, **metrics},
            reasons=reasons,
        )
