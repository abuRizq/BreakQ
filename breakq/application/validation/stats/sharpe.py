"""Sharpe-ratio inference: PSR, DSR, minTRL, HAC-adjusted standard errors.

References
----------
- Bailey & López de Prado (2012), "The Sharpe Ratio Efficient Frontier"
  (PSR + minTRL; the Mertens (2002) estimator variance).
- Bailey & López de Prado (2014), "The Deflated Sharpe Ratio: Correcting for
  Selection Bias, Backtest Overfitting and Non-Normality" (DSR, expected
  maximum Sharpe under the null of N independent trials).
- Lo (2002), "The Statistics of Sharpe Ratios" (serial-correlation-adjusted
  standard errors; we apply the variance-ratio inflation to the estimator SE).

Conventions
-----------
- All Sharpe ratios here are **per-bar** (non-annualized) — annualization
  cancels out of every z-statistic and only obscures the units.
- Standard deviations use ``ddof=1``; skew/kurtosis are bias-corrected
  (``scipy.stats.skew/kurtosis`` with ``bias=False``); kurtosis is
  **non-excess** (Gaussian = 3).  One consistent basis end-to-end — the old
  stack mixed ddof=0 moments into ddof=1 Sharpe formulas.
- Every function degrades to ``nan`` (never raises) on degenerate input so
  suite code can gate on ``isnan`` explicitly.
"""
from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np

EULER_GAMMA = 0.5772156649015329


def _clean(returns) -> np.ndarray:
    x = np.asarray(returns, dtype=float).ravel()
    return x[np.isfinite(x)]


class SharpeMoments(NamedTuple):
    """The estimator inputs: per-bar SR + the higher moments that widen its CI."""
    sharpe: float
    skew: float
    kurtosis: float   # non-excess (Gaussian = 3)
    n: int


def sharpe_moments(returns) -> SharpeMoments:
    """Per-bar Sharpe (ddof=1) plus bias-corrected skew / non-excess kurtosis."""
    from scipy import stats as sps

    x = _clean(returns)
    n = x.size
    if n < 4:                      # bias-corrected kurtosis needs n >= 4
        return SharpeMoments(float("nan"), float("nan"), float("nan"), n)
    sd = float(np.std(x, ddof=1))
    if sd <= 0.0 or not math.isfinite(sd):
        return SharpeMoments(float("nan"), float("nan"), float("nan"), n)
    sr = float(np.mean(x)) / sd
    skew = float(sps.skew(x, bias=False))
    kurt = float(sps.kurtosis(x, fisher=False, bias=False))
    return SharpeMoments(sr, skew, kurt, n)


def per_bar_sharpe(returns) -> float:
    """Non-annualized SR = mean/std (ddof=1); nan when undefined."""
    return sharpe_moments(returns).sharpe


def sharpe_se(moments: SharpeMoments) -> float:
    """Mertens (2002) standard error of the SR estimator.

    ``SE = sqrt((1 - skew*SR + (kurt-1)/4 * SR^2) / (n - 1))`` — the same
    variance that sits in the PSR denominator (Bailey-LdP 2012, eq. 9).
    """
    sr, skew, kurt, n = moments
    if n < 2 or not math.isfinite(sr):
        return float("nan")
    var_num = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if var_num <= 0.0 or not math.isfinite(var_num):
        # Extreme higher moments can push the plug-in variance negative; fall
        # back to the Gaussian value rather than fabricating certainty.
        var_num = 1.0
    return math.sqrt(var_num / (n - 1))


def hac_variance_ratio(returns, max_lags: int | None = None) -> float:
    """Lo (2002) variance-ratio inflation of the SR estimator under serial
    correlation: ``VR = 1 + 2 * sum_{k=1..q} (1 - k/(q+1)) * rho_k`` (Bartlett
    weights, Newey-West automatic lag ``q = floor(4 * (n/100)^(2/9))``).

    Returns 1.0 for iid-like data; > 1 inflates the SE (positive autocorr),
    values are floored at a small positive so a pathological estimate can never
    *shrink* uncertainty below the iid case by more than 50%.
    """
    from statsmodels.tsa.stattools import acf

    x = _clean(returns)
    n = x.size
    if n < 20 or float(np.std(x, ddof=1)) <= 0.0:
        return 1.0
    q = max_lags if max_lags is not None else int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
    q = max(1, min(q, n // 4))
    rho = acf(x, nlags=q, fft=True)[1:]
    weights = 1.0 - np.arange(1, q + 1) / (q + 1.0)
    vr = 1.0 + 2.0 * float(np.sum(weights * rho))
    if not math.isfinite(vr):
        return 1.0
    return max(vr, 0.5)


class SharpeInference(NamedTuple):
    """One coherent inference bundle over a return series."""
    sharpe: float          # per-bar SR
    se: float              # Mertens SE (iid basis)
    hac_ratio: float       # Lo variance-ratio inflation (1.0 = iid)
    se_hac: float          # SE * sqrt(hac_ratio) — the SE that should gate
    skew: float
    kurtosis: float
    n: int


def sharpe_inference(returns, *, max_lags: int | None = None) -> SharpeInference:
    m = sharpe_moments(returns)
    se = sharpe_se(m)
    vr = hac_variance_ratio(returns, max_lags=max_lags)
    se_hac = se * math.sqrt(vr) if math.isfinite(se) else float("nan")
    return SharpeInference(m.sharpe, se, vr, se_hac, m.skew, m.kurtosis, m.n)


def _psr_from(sr: float, se: float, sr_benchmark: float) -> float:
    from scipy.stats import norm

    if not (math.isfinite(sr) and math.isfinite(se)) or se <= 0.0:
        return float("nan")
    return float(norm.cdf((sr - sr_benchmark) / se))


def probabilistic_sharpe(returns, sr_benchmark: float = 0.0, *, hac: bool = False) -> float:
    """PSR = P[true SR > sr_benchmark] given the observed track record.

    ``hac=True`` inflates the estimator SE by the Lo variance ratio, so
    autocorrelated equity curves stop overstating their own significance.
    """
    inf = sharpe_inference(returns)
    return _psr_from(inf.sharpe, inf.se_hac if hac else inf.se, sr_benchmark)


def expected_max_sharpe(sr_std: float, n_trials: int) -> float:
    """E[max SR] across ``n_trials`` independent zero-skill trials whose SR
    estimator has standard deviation ``sr_std`` (Bailey-LdP 2014, eq. 5)."""
    from scipy.stats import norm

    if n_trials <= 1 or not math.isfinite(sr_std) or sr_std <= 0.0:
        return 0.0
    n = float(n_trials)
    return float(sr_std * ((1.0 - EULER_GAMMA) * norm.ppf(1.0 - 1.0 / n)
                           + EULER_GAMMA * norm.ppf(1.0 - 1.0 / (n * math.e))))


class DSRResult(NamedTuple):
    dsr: float             # deflated PSR
    psr: float             # undeflated PSR at the same basis
    sr_benchmark: float    # the expected-max haircut actually applied
    n_trials: int


def deflated_sharpe(returns, n_trials: int, *, hac: bool = False) -> DSRResult:
    """DSR = PSR evaluated against the expected maximum SR of ``n_trials``
    zero-skill searches (the multiple-testing haircut).

    The expected-max benchmark uses the **iid analytic estimator SE** (the
    stable selection-bias variance basis — deliberately NOT fold dispersion or
    the HAC-inflated SE, which measure regime heterogeneity, not search
    breadth); ``hac=True`` applies the autocorrelation correction to the
    *inference* about the observed SR.
    """
    inf = sharpe_inference(returns)
    sr0 = expected_max_sharpe(inf.se, max(1, int(n_trials)))
    se = inf.se_hac if hac else inf.se
    dsr = _psr_from(inf.sharpe, se, sr0)
    psr = _psr_from(inf.sharpe, se, 0.0)
    return DSRResult(dsr, psr, sr0, max(1, int(n_trials)))


def min_track_record_length(returns, sr_benchmark: float = 0.0,
                            alpha: float = 0.05, *, hac: bool = False) -> float:
    """minTRL (Bailey-LdP 2012): the number of bars needed for PSR(sr_benchmark)
    to clear ``1 - alpha`` at the observed SR/skew/kurtosis.  ``inf`` when the
    observed SR does not exceed the benchmark.
    """
    from scipy.stats import norm

    inf = sharpe_inference(returns)
    sr, skew, kurt = inf.sharpe, inf.skew, inf.kurtosis
    if not math.isfinite(sr) or sr <= sr_benchmark:
        return float("inf")
    var_num = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if var_num <= 0.0 or not math.isfinite(var_num):
        var_num = 1.0
    if hac:
        var_num *= inf.hac_ratio
    z = float(norm.ppf(1.0 - alpha))
    return float(1.0 + var_num * (z / (sr - sr_benchmark)) ** 2)
