"""Multiple-testing corrections for candidate populations (data-snooping).

Given a performance matrix ``perf`` of shape (M candidates, T periods) — each
row a candidate's per-period performance relative to the benchmark (0 for raw
returns) — these tests ask whether the *best-looking* candidate is genuinely
superior once the breadth of the search is accounted for:

- **White's Reality Check** (White 2000): bootstrap distribution of the
  maximum mean-performance statistic across all candidates.
- **Hansen's SPA** (Hansen 2005): studentized + consistently recentered — more
  power when the pool contains obviously-bad candidates.
- **Romano-Wolf StepM** (Romano & Wolf 2005): stepwise FWER control that
  identifies EVERY significantly superior candidate, not just the max.
- **Benjamini-Hochberg FDR**: thin wrapper over statsmodels for per-candidate
  p-value control when FWER is too strict.

All bootstrap procedures resample **time indices once, shared across every
candidate** (stationary bootstrap) — resampling candidates independently would
destroy the cross-candidate dependence the tests exist to handle.
"""
from __future__ import annotations

import math
from typing import NamedTuple, Sequence

import numpy as np

from .bootstrap import iter_stationary_bootstrap_indices, politis_white_block_length


def _prep(perf) -> np.ndarray:
    p = np.asarray(perf, dtype=float)
    if p.ndim != 2:
        raise ValueError(f"perf matrix must be 2-D (candidates, periods); got {p.shape}")
    return p


def _bootstrap_means(perf: np.ndarray, n_boot: int, rng: np.random.Generator,
                     mean_block: float | None) -> np.ndarray:
    """(B, M) matrix of resampled candidate means, one shared time-resample per row."""
    m, t = perf.shape
    if mean_block is None:
        # Pool the candidates' autocorrelation scale: median of per-row estimates
        # over a small sample of rows (cheap, robust).
        rows = perf[:: max(1, m // 8)][:8]
        est = [politis_white_block_length(r).stationary for r in rows]
        mean_block = float(np.median(est)) if est else max(1.0, t ** (1.0 / 3.0))
    out = np.empty((n_boot, m))
    pos = 0
    for batch in iter_stationary_bootstrap_indices(t, n_boot, mean_block, rng):
        for row in batch:
            out[pos] = perf[:, row].mean(axis=1)
            pos += 1
    return out


class RealityCheckResult(NamedTuple):
    p_value: float
    statistic: float        # sqrt(T) * max_k mean_k
    best_index: int
    n_boot: int


def whites_reality_check(perf, n_boot: int, rng: np.random.Generator,
                         mean_block: float | None = None) -> RealityCheckResult:
    """H0: no candidate beats the benchmark (max_k E[f_k] <= 0)."""
    perf = _prep(perf)
    m, t = perf.shape
    means = perf.mean(axis=1)
    stat = math.sqrt(t) * float(means.max())
    best = int(means.argmax())
    boot = _bootstrap_means(perf, n_boot, rng, mean_block)          # (B, M)
    v_star = math.sqrt(t) * (boot - means[None, :]).max(axis=1)      # (B,)
    p = (1.0 + float(np.sum(v_star >= stat))) / (n_boot + 1.0)
    return RealityCheckResult(p, stat, best, n_boot)


class SPAResult(NamedTuple):
    p_value: float          # the consistent SPA_c p-value
    statistic: float        # max(0, max_k sqrt(T) mean_k / omega_k)
    best_index: int
    n_boot: int


def hansen_spa(perf, n_boot: int, rng: np.random.Generator,
               mean_block: float | None = None) -> SPAResult:
    """Hansen (2005) test for Superior Predictive Ability (consistent variant)."""
    perf = _prep(perf)
    m, t = perf.shape
    means = perf.mean(axis=1)

    boot = _bootstrap_means(perf, n_boot, rng, mean_block)           # (B, M)
    dev = boot - means[None, :]
    omega = np.sqrt(t) * dev.std(axis=0, ddof=1)                     # sqrt(T)*SE of mean
    omega = np.where(omega > 1e-12, omega, 1e-12)

    t_stats = math.sqrt(t) * means / omega
    stat = max(0.0, float(t_stats.max()))
    best = int(t_stats.argmax())

    # Consistent recentering: candidates whose mean is significantly negative
    # keep their (negative) center so they cannot inflate the null max; the
    # rest are centered at the null boundary 0.
    threshold = -(omega / math.sqrt(t)) * math.sqrt(2.0 * math.log(math.log(max(t, 3))))
    center = np.where(means <= threshold, means, 0.0)

    # Bootstrap mean under H0 = (resample deviation) + (recentered mean).
    t_star = math.sqrt(t) * (dev + center[None, :]) / omega[None, :]
    v_star = np.maximum(0.0, t_star.max(axis=1))
    p = (1.0 + float(np.sum(v_star >= stat))) / (n_boot + 1.0)
    return SPAResult(p, stat, best, n_boot)


class StepMResult(NamedTuple):
    rejected: tuple          # indices of candidates declared significantly superior
    critical_values: tuple   # the max-stat critical value at each step
    n_steps: int


def romano_wolf_stepm(perf, n_boot: int, rng: np.random.Generator,
                      alpha: float = 0.05,
                      mean_block: float | None = None) -> StepMResult:
    """Stepwise multiple testing (FWER alpha): returns EVERY candidate whose
    studentized mean survives the max-statistic critical value, re-computed as
    rejected candidates leave the pool."""
    perf = _prep(perf)
    m, t = perf.shape
    means = perf.mean(axis=1)
    boot = _bootstrap_means(perf, n_boot, rng, mean_block)
    dev = boot - means[None, :]
    omega = np.sqrt(t) * dev.std(axis=0, ddof=1)
    omega = np.where(omega > 1e-12, omega, 1e-12)
    t_stats = math.sqrt(t) * means / omega
    t_star = math.sqrt(t) * dev / omega[None, :]                     # (B, M)

    active = np.ones(m, dtype=bool)
    rejected: list[int] = []
    crit_values: list[float] = []
    while True:
        if not active.any():
            break
        max_star = t_star[:, active].max(axis=1)
        crit = float(np.quantile(max_star, 1.0 - alpha))
        crit_values.append(crit)
        new = [int(k) for k in np.flatnonzero(active) if t_stats[k] > crit]
        if not new:
            break
        for k in new:
            active[k] = False
        rejected.extend(new)
    return StepMResult(tuple(sorted(rejected)), tuple(crit_values), len(crit_values))


def candidate_pvalues(perf, n_boot: int, rng: np.random.Generator,
                      mean_block: float | None = None) -> tuple:
    """One-sided bootstrap p-value per candidate (H0: E[f_k] <= 0), using ONE
    shared time-resampling across candidates — the raw inputs for BH-FDR."""
    perf = _prep(perf)
    means = perf.mean(axis=1)
    boot = _bootstrap_means(perf, n_boot, rng, mean_block)
    dev = boot - means[None, :]
    p = ((dev >= means[None, :]).sum(axis=0) + 1.0) / (n_boot + 1.0)
    return tuple(float(x) for x in p)


class FDRResult(NamedTuple):
    rejected: tuple          # indices surviving BH at the given FDR level
    adjusted_p: tuple


def benjamini_hochberg(p_values: Sequence[float], alpha: float = 0.05) -> FDRResult:
    """Benjamini-Hochberg FDR control (delegates to statsmodels)."""
    from statsmodels.stats.multitest import multipletests

    p = np.asarray(list(p_values), dtype=float)
    if p.size == 0:
        return FDRResult((), ())
    reject, adj, _, _ = multipletests(p, alpha=alpha, method="fdr_bh")
    return FDRResult(tuple(int(i) for i in np.flatnonzero(reject)),
                     tuple(float(v) for v in adj))
