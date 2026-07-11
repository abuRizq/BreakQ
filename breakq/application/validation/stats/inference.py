"""Small-sample and dependent-data inference helpers used by the suites."""
from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np

from .bootstrap import BootstrapCI, percentile_ci, stationary_bootstrap_stat


class PairedFoldTest(NamedTuple):
    """Paired IS-vs-OOS fold evidence (delta = OOS - IS)."""
    n: int
    median_delta: float
    wilcoxon_p: float     # one-sided: H1 median delta < 0 (degradation)
    ttest_p: float        # one-sided paired t, same H1


def paired_fold_test(is_values, oos_values) -> PairedFoldTest:
    """Paired Wilcoxon signed-rank + paired t on per-fold (IS, OOS) metrics.

    Replaces the old stack's ratio-of-means WFE: paired tests keep the fold
    pairing, are robust near zero, and yield honest p-values.
    """
    from scipy import stats as sps

    a = np.asarray(is_values, dtype=float)
    b = np.asarray(oos_values, dtype=float)
    ok = np.isfinite(a) & np.isfinite(b)
    a, b = a[ok], b[ok]
    n = a.size
    if n < 3:
        return PairedFoldTest(n, float("nan"), float("nan"), float("nan"))
    delta = b - a
    median_delta = float(np.median(delta))
    if np.allclose(delta, 0.0):
        return PairedFoldTest(n, 0.0, 1.0, 1.0)
    try:
        w = sps.wilcoxon(delta, alternative="less")
        w_p = float(w.pvalue)
    except ValueError:
        w_p = float("nan")
    t = sps.ttest_rel(b, a, alternative="less")
    return PairedFoldTest(n, median_delta, w_p, float(t.pvalue))


class HACMeanTest(NamedTuple):
    mean: float
    t_stat: float
    p_value: float        # one-sided (H1: mean > 0)
    lrv: float            # Newey-West long-run variance
    lags: int
    n: int


def hac_mean_test(x, max_lags: int | None = None) -> HACMeanTest:
    """Newey-West (Bartlett-kernel) t-test that E[x] > 0 — the serially-robust
    replacement for the old IID t-test on trade R-multiples."""
    from scipy.stats import norm

    v = np.asarray(x, dtype=float).ravel()
    v = v[np.isfinite(v)]
    n = v.size
    if n < 3:
        return HACMeanTest(float("nan"), float("nan"), float("nan"),
                           float("nan"), 0, n)
    mean = float(v.mean())
    d = v - mean
    q = max_lags if max_lags is not None else int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
    q = max(0, min(q, n - 2))
    gamma0 = float(np.dot(d, d)) / n
    lrv = gamma0
    for k in range(1, q + 1):
        w = 1.0 - k / (q + 1.0)
        lrv += 2.0 * w * float(np.dot(d[:-k], d[k:])) / n
    lrv = max(lrv, 1e-18)
    se = math.sqrt(lrv / n)
    t_stat = mean / se
    p = float(norm.sf(t_stat))
    return HACMeanTest(mean, t_stat, p, lrv, q, n)


def mean_ci_stationary(x, n_boot: int, rng: np.random.Generator,
                       alpha: float = 0.05) -> BootstrapCI:
    """Stationary-bootstrap CI of the mean (dependence-aware)."""
    dist = stationary_bootstrap_stat(x, lambda r: float(np.mean(r)), n_boot, rng)
    return percentile_ci(dist, alpha)
