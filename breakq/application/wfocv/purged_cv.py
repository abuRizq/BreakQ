"""Engine 2 — Purged K-Fold Cross-Validation & Bias Audit.

Walk-forward proves the edge *survives forward in time*; this engine asks the
orthogonal question — **is the headline Sharpe statistically real, or an artefact
of luck and selection bias?**

It partitions real history into ``n_folds`` contiguous, purged/embargoed OOS
folds (a leakage gap is trimmed at every seam so a trade cannot straddle a fold
boundary) and re-runs the pipeline cold on each.  It then runs the canonical
institutional bias audit on the full-sample returns:

    PSR  Probabilistic Sharpe Ratio — discounts the observed Sharpe for short
         samples and for skew/kurtosis (a fat-tailed, negatively-skewed curve is
         far less trustworthy than a Gaussian one at the same Sharpe).
    DSR  Deflated Sharpe Ratio — additionally haircuts for multiple testing: the
         benchmark is the *expected maximum* Sharpe a search over ``n_trials``
         configurations would surface by chance (variance estimated from the
         cross-fold Sharpe dispersion).  DSR below the floor is the signature of
         an over-fit, cherry-picked result and **fails** the audit.

The IS-vs-OOS *overfit gap* and the applied purge/embargo are recorded in the
bias log for the tear-sheet.
"""
from __future__ import annotations

import logging

import numpy as np

from breakq.shared.config import WFOCVPurgedConfig
from .harness import WFOCVHarness
from .result import FAIL, PASS, WARN, EngineReport, skip_report
from .stats import deflated_sharpe, per_bar_sharpe, probabilistic_sharpe, sharpe_estimator_std
from .windows import embargo_end, equal_time_blocks

log = logging.getLogger(__name__)

ENGINE = "Purged CV & Bias Audit"
KEY = "purged_cv"

# Stable fallback for the DSR's multiple-testing trial count when the config
# leaves it unset (`n_trials <= 0`).  The Deflated Sharpe Ratio deflates the
# observed Sharpe against the BEST Sharpe a search over N strategy
# *configurations* would surface by chance, so N must reflect search breadth.
# The old fallback used `n_folds` (4-6) — a category error: a CV structural
# parameter is not a search count, and it made the verdict depend on the
# `--quick` budget (which shrinks n_folds).  20 is a deliberately conservative
# assumed search breadth (a single optimizer grid already exceeds it); set
# `wfocv.purged_cv.n_trials` to the real config-search count for a calibrated audit.
DSR_DEFAULT_TRIALS = 20


def _returns(eval_result) -> np.ndarray:
    eq = eval_result.equity
    if eq is None or len(eq) < 3:
        return np.array([], dtype=float)
    return eq.pct_change().dropna().to_numpy(dtype=float)


class PurgedCVBiasAudit:
    def __init__(self, cfg: WFOCVPurgedConfig):
        self.cfg = cfg

    def run(self, harness: WFOCVHarness, baseline=None) -> EngineReport:
        c = self.cfg
        if not c.enabled:
            return skip_report(ENGINE, KEY, "disabled in config")

        base = baseline if baseline is not None else harness.evaluate(label="full-sample")
        base_returns = _returns(base)
        if len(base_returns) < 10 or base.n_trades == 0:
            return skip_report(ENGINE, KEY, "full-sample run produced too little to audit")

        # ── purged K-fold OOS evaluation ───────────────────────────────
        n_folds = max(2, int(c.n_folds))
        blocks = equal_time_blocks(harness.t_min, harness.t_max, n_folds)
        fold_reports: list = []
        fold_sharpes: list = []
        for i, (start, end) in enumerate(blocks):
            emb_end = embargo_end(start, end, c.embargo_frac, c.purge_bars, harness.timeframe)
            res = harness.evaluate(start=start, end=emb_end, label=f"fold{i}")
            r = _returns(res)
            sr = per_bar_sharpe(r)
            fold_sharpes.append(sr)
            fold_reports.append({
                "fold": i,
                "window": [str(start), str(emb_end)],
                "trades": res.n_trades,
                "return": round(res.total_return, 4),
                "sharpe": round(res.sharpe, 4),
                "per_bar_sharpe": round(sr, 6),
                "avg_r": round(res.metric("avg_r"), 4),
                "profit_factor": round(res.profit_factor, 3),
            })

        fold_ret = np.array([f["return"] for f in fold_reports], dtype=float)
        positive_fraction = float(np.mean(fold_ret > 0)) if len(fold_ret) else 0.0
        mean_fold_oos_sharpe = float(np.mean([f["sharpe"] for f in fold_reports])) if fold_reports else 0.0

        # ── the bias audit (PSR / DSR on the full-sample returns) ──────
        sr_hat = per_bar_sharpe(base_returns)
        psr = probabilistic_sharpe(base_returns, sr_benchmark=0.0, sr_hat=sr_hat)
        n_trials = int(c.n_trials) if c.n_trials and c.n_trials > 0 else DSR_DEFAULT_TRIALS
        # The DSR benchmark uses the stable analytic Sharpe-estimator std (the PSR
        # denominator), NOT the noisy cross-fold Sharpe dispersion — see
        # stats.sharpe_estimator_std for why (regime variance != selection-bias
        # variance, and the fold-based estimate made the verdict swing with the
        # fetch window).  fold_sharpes are still reported as regime telemetry below.
        dsr, sr0 = deflated_sharpe(base_returns, n_trials, sr_hat=sr_hat)
        # both sides annualized (compute_metrics already annualizes res.sharpe)
        overfit_gap = round(base.sharpe - mean_fold_oos_sharpe, 4)

        reasons: list = []
        bias_log: list = []
        if sr_hat <= 0:
            verdict = FAIL
            reasons.append("no in-sample edge to audit (full-sample Sharpe <= 0)")
        elif dsr < c.min_dsr:
            verdict = FAIL
            reasons.append(f"Deflated Sharpe {dsr:.2f} < floor {c.min_dsr:.2f}: after a "
                           f"multiple-testing haircut (~{n_trials} trials) the edge is "
                           f"indistinguishable from selection-bias luck - over-fit signature")
            bias_log.append(f"DSR {dsr:.3f} below floor - likely multiple-testing / selection bias")
        elif psr < c.min_psr:
            verdict = WARN
            reasons.append(f"Probabilistic Sharpe {psr:.2f} < {c.min_psr:.2f}: the edge is real "
                           f"but marginally significant given sample length and tail shape")
        elif positive_fraction < c.min_positive_fraction:
            verdict = WARN
            reasons.append(f"only {positive_fraction*100:.0f}% of purged folds net-positive "
                           f"(< {c.min_positive_fraction*100:.0f}% floor): uneven across regimes")
        else:
            verdict = PASS
            reasons.append(f"bias-audited edge: PSR {psr:.2f}, DSR {dsr:.2f} "
                           f"(~{n_trials}-trial deflation), {positive_fraction*100:.0f}% of "
                           f"{n_folds} purged folds positive")

        if overfit_gap > 0:
            bias_log.append(f"IS->OOS overfit gap {overfit_gap:+.2f} Sharpe "
                            f"(full-sample {base.sharpe:.2f} vs mean fold "
                            f"{mean_fold_oos_sharpe:.2f})")
        bias_log.append(f"purge/embargo applied at every fold seam (embargo_frac={c.embargo_frac})")

        score = round(0.45 * dsr + 0.30 * psr + 0.25 * positive_fraction, 4)

        # Sampling std of the Sharpe estimate (the DSR's variance basis) + the raw
        # cross-fold per-bar Sharpe dispersion (regime telemetry only — see above).
        sr_std = sharpe_estimator_std(base_returns, sr_hat=sr_hat)
        fold_sr_arr = np.array(fold_sharpes, dtype=float)
        fold_sr_dispersion = float(fold_sr_arr.std(ddof=1)) if len(fold_sr_arr) >= 2 else 0.0

        metrics = {
            "n_folds": n_folds,
            "n_trials": n_trials,
            "full_sample_sharpe": round(base.sharpe, 4),
            "per_bar_sharpe": round(sr_hat, 6),
            "sr_estimator_std": round(sr_std, 6),
            "psr": round(psr, 4),
            "dsr": round(dsr, 4),
            "sr0_benchmark": round(sr0, 6),
            "min_psr": c.min_psr,
            "min_dsr": c.min_dsr,
            "oos_positive_fraction": round(positive_fraction, 4),
            "mean_fold_oos_sharpe": round(mean_fold_oos_sharpe, 4),
            "fold_sharpe_dispersion": round(fold_sr_dispersion, 6),
            "overfit_gap_sharpe": overfit_gap,
        }
        headline = (f"PSR {psr:.2f} | DSR {dsr:.2f} (~{n_trials} trials) | "
                    f"{positive_fraction*100:.0f}% of {n_folds} purged folds positive")
        return EngineReport(
            ENGINE, KEY, verdict, score, headline,
            metrics=metrics,
            details={"folds": fold_reports, "bias_log": bias_log},
            reasons=reasons,
        )
