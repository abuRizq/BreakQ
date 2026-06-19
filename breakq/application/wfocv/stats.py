"""Self-contained quantitative statistics for the WFO-CV bias audit.

No scipy dependency (the project ships none): the standard-normal CDF comes from
``math.erfc`` and its inverse from Acklam's rational approximation (≈1.1e-9 max
absolute error — far tighter than any threshold we test against).

The headline estimators are the institutional defences against an over-fit
Sharpe ratio (Bailey & López de Prado):

    PSR  Probabilistic Sharpe Ratio — P[true SR > benchmark] given the observed
         SR, sample length and the return distribution's skew/kurtosis.  A high
         Sharpe on short, fat-tailed, negatively-skewed returns is correctly
         discounted.
    DSR  Deflated Sharpe Ratio — PSR evaluated against the *expected maximum*
         Sharpe under N independent trials, i.e. a multiple-testing (selection-
         bias) correction.  The more configurations a researcher searched, the
         higher the Sharpe must clear to be deemed real.
"""
from __future__ import annotations

import math

import numpy as np

_EULER_MASCHERONI = 0.5772156649015329


def norm_cdf(x: float) -> float:
    """Standard-normal CDF Φ(x)."""
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def norm_ppf(p: float) -> float:
    """Inverse standard-normal CDF Φ⁻¹(p) via Acklam's approximation."""
    if p <= 0.0:
        return -math.inf
    if p >= 1.0:
        return math.inf
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00]
    plow, phigh = 0.02425, 1.0 - 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
           (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)


def per_bar_sharpe(returns: np.ndarray) -> float:
    """Non-annualized (per-observation) Sharpe of a return series."""
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    if len(r) < 2:
        return 0.0
    sd = float(r.std(ddof=1))
    return float(r.mean()) / sd if sd > 0 else 0.0


def probabilistic_sharpe(returns: np.ndarray, sr_benchmark: float = 0.0,
                         sr_hat: float | None = None) -> float:
    """PSR(sr_benchmark): P[true per-bar SR > sr_benchmark].

    ``sr_hat`` may be supplied to evaluate the bias-corrected estimate at the
    same observed Sharpe used elsewhere (e.g. the full-sample SR).
    """
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    n = len(r)
    if n < 3:
        return 0.0
    sr = per_bar_sharpe(r) if sr_hat is None else float(sr_hat)
    skew = float(_skew(r))
    kurt = float(_kurtosis(r))  # non-excess (normal == 3)
    denom = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr
    if denom <= 0:
        # Pathological moments; fall back to the Gaussian PSR.
        denom = 1.0
    z = (sr - sr_benchmark) * math.sqrt(n - 1) / math.sqrt(denom)
    return norm_cdf(z)


def sharpe_estimator_std(returns: np.ndarray, sr_hat: float | None = None) -> float:
    """Sampling standard deviation of the per-bar Sharpe *estimator* (Lo 2002):

        SE(SR_hat) ≈ √[ (1 - γ3·SR + ((γ4 - 1)/4)·SR²) / (n - 1) ]

    i.e. the square root of the PSR denominator over (n-1).  This is the stable,
    canonical dispersion of the Sharpe estimate and the correct basis for the
    Deflated Sharpe Ratio's expected-maximum benchmark.

    It deliberately does **not** use the cross-fold Sharpe dispersion.  That
    quantity is dominated by *regime heterogeneity* — which the walk-forward and
    CPCV engines already audit directly — is estimated from only a handful of
    folds, and made the DSR lurch with the fetch window and fold count (a strategy
    with a steady positive edge but regime-varying Sharpe was over-deflated and
    failed for the wrong reason).  Folding regime variance into the DSR
    double-counts path risk and destabilises the multiple-testing haircut, which
    should measure selection bias alone.
    """
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    n = len(r)
    if n < 3:
        return 0.0
    sr = per_bar_sharpe(r) if sr_hat is None else float(sr_hat)
    skew = float(_skew(r))
    kurt = float(_kurtosis(r))  # non-excess (normal == 3)
    denom = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr
    if denom <= 0:
        denom = 1.0
    return math.sqrt(denom / (n - 1))


def expected_max_sharpe(sr_std: float, n_trials: int) -> float:
    """Expected maximum per-bar Sharpe under ``n_trials`` independent null trials
    whose Sharpe estimates have sampling dispersion ``sr_std``:

        ``E[max] ≈ sr_std · [(1-γ)·Φ⁻¹(1 - 1/N) + γ·Φ⁻¹(1 - 1/(N·e))]``

    where γ is Euler-Mascheroni.  This is the benchmark the Deflated Sharpe Ratio
    must clear.
    """
    s = float(sr_std)
    n = max(2, int(n_trials))
    if not np.isfinite(s) or s <= 0:
        return 0.0
    g = _EULER_MASCHERONI
    term = (1.0 - g) * norm_ppf(1.0 - 1.0 / n) + g * norm_ppf(1.0 - 1.0 / (n * math.e))
    return s * term


def deflated_sharpe(returns: np.ndarray, n_trials: int, sr_hat: float | None = None,
                    sr_std: float | None = None) -> tuple[float, float]:
    """Deflated Sharpe Ratio and the SR0 benchmark it was measured against.

    Returns ``(dsr, sr0)`` where ``dsr = PSR(SR0)`` — the probability the strategy
    beats the best Sharpe a lucky search over ``n_trials`` configurations would be
    expected to surface by chance.  The dispersion of the Sharpe estimate defaults
    to the stable analytic estimator std (:func:`sharpe_estimator_std`); pass an
    explicit ``sr_std`` only if you have genuine multi-trial Sharpe samples.
    """
    if sr_std is None:
        sr_std = sharpe_estimator_std(returns, sr_hat=sr_hat)
    sr0 = expected_max_sharpe(sr_std, n_trials)
    dsr = probabilistic_sharpe(returns, sr_benchmark=sr0, sr_hat=sr_hat)
    return dsr, sr0


def _skew(r: np.ndarray) -> float:
    n = len(r)
    if n < 3:
        return 0.0
    m = r.mean()
    sd = r.std(ddof=0)
    if sd <= 0:
        return 0.0
    return float(np.mean(((r - m) / sd) ** 3))


def _kurtosis(r: np.ndarray) -> float:
    """Non-excess kurtosis (Gaussian == 3.0)."""
    n = len(r)
    if n < 4:
        return 3.0
    m = r.mean()
    sd = r.std(ddof=0)
    if sd <= 0:
        return 3.0
    return float(np.mean(((r - m) / sd) ** 4))


def path_metrics(returns: np.ndarray, bars_per_year: float) -> dict:
    """Annualized Sharpe, total return and max drawdown of a return path."""
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    if len(r) < 2:
        return {"sharpe": 0.0, "total_return": 0.0, "max_drawdown": 0.0, "n_bars": int(len(r))}
    sd = float(r.std(ddof=0))
    sharpe = (float(r.mean()) / sd * math.sqrt(bars_per_year)) if sd > 0 else 0.0
    equity = np.cumprod(1.0 + r)
    peak = np.maximum.accumulate(equity)
    dd = float((equity / peak - 1.0).min())
    total = float(equity[-1] - 1.0)
    return {"sharpe": sharpe, "total_return": total, "max_drawdown": dd, "n_bars": int(len(r))}


def percentile_summary(values: np.ndarray, pcts=(5, 25, 50, 75, 95)) -> dict:
    """Mean/std + a percentile fan of a distribution (for the OOS metric fan)."""
    v = np.asarray(values, dtype=float)
    v = v[np.isfinite(v)]
    if len(v) == 0:
        return {"n": 0}
    out = {"n": int(len(v)), "mean": float(v.mean()), "std": float(v.std(ddof=0))}
    for p in pcts:
        out[f"p{p}"] = float(np.percentile(v, p))
    return out
