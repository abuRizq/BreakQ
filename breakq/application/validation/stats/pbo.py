"""Probability of Backtest Overfitting via CSCV.

Bailey, Borwein, López de Prado & Zhu (2015), "The Probability of Backtest
Overfitting": partition the time axis into S equal blocks; for every choice of
S/2 blocks as in-sample, pick the configuration with the best IS performance
and observe its *relative rank* out-of-sample.  If selection is skillful the
IS winner stays near the top OOS; if it was noise-mining, its OOS rank is
uniform.  PBO = P(logit(relative OOS rank) <= 0) — the probability that the
selected configuration underperforms the OOS median.

Inputs are a plain (M configurations x T periods) performance matrix — the
grid runner assembles it from per-block backtest returns; this module is pure
math.
"""
from __future__ import annotations

import math
from itertools import combinations
from typing import NamedTuple

import numpy as np


class PBOResult(NamedTuple):
    pbo: float                  # P(lambda <= 0); nan when not computable
    n_combinations: int
    lambdas: np.ndarray         # logit of the IS-winner's relative OOS rank
    degradation_slope: float    # OLS slope of (OOS perf) on (IS perf) of the winner
    degradation_intercept: float
    prob_oos_loss: float        # share of combinations where the IS winner lost OOS
    n_splits: int


def _block_stats(perf: np.ndarray, n_splits: int):
    """Per-(config, block) sums / sums-of-squares / counts for O(1) combination stats."""
    m, t = perf.shape
    usable = (t // n_splits) * n_splits
    trimmed = perf[:, :usable]
    blocks = trimmed.reshape(m, n_splits, -1)          # (M, S, t/S)
    return blocks.sum(axis=2), (blocks ** 2).sum(axis=2), blocks.shape[2]


def _sharpe_like(sums: np.ndarray, sumsqs: np.ndarray, count: int) -> np.ndarray:
    """Vectorized mean/std (ddof=1) per config over an aggregated block set."""
    mean = sums / count
    var = (sumsqs - count * mean ** 2) / max(count - 1, 1)
    sd = np.sqrt(np.maximum(var, 1e-18))
    return mean / sd


def cscv_pbo(perf, n_splits: int = 16, *, max_combinations: int = 3000,
             rng: np.random.Generator | None = None) -> PBOResult:
    """CSCV over an (M configs x T periods) matrix; ranks by per-period Sharpe.

    ``n_splits`` is forced even.  When C(S, S/2) exceeds ``max_combinations``
    a seeded uniform sample of combinations is used instead of the full
    enumeration.
    """
    perf = np.asarray(perf, dtype=float)
    if perf.ndim != 2:
        raise ValueError(f"perf matrix must be 2-D (configs, periods); got {perf.shape}")
    m, t = perf.shape
    n_splits = max(2, int(n_splits) - (int(n_splits) % 2))
    empty = np.empty(0)
    if m < 2 or t < 2 * n_splits:
        return PBOResult(float("nan"), 0, empty, float("nan"), float("nan"),
                         float("nan"), n_splits)

    sums, sumsqs, per_block = _block_stats(perf, n_splits)   # (M, S)

    all_blocks = frozenset(range(n_splits))
    total = math.comb(n_splits, n_splits // 2)
    if total <= max_combinations:
        combos = list(combinations(range(n_splits), n_splits // 2))
    else:
        rng = rng or np.random.default_rng(0)
        seen: set[tuple] = set()
        while len(seen) < max_combinations:
            pick = tuple(sorted(rng.choice(n_splits, size=n_splits // 2, replace=False)))
            seen.add(pick)
        combos = sorted(seen)

    lambdas = np.empty(len(combos))
    is_perf = np.empty(len(combos))
    oos_perf = np.empty(len(combos))
    for i, is_blocks in enumerate(combos):
        is_idx = np.fromiter(is_blocks, dtype=int)
        oos_idx = np.fromiter(sorted(all_blocks - set(is_blocks)), dtype=int)
        count_is = per_block * is_idx.size
        count_oos = per_block * oos_idx.size
        sr_is = _sharpe_like(sums[:, is_idx].sum(axis=1),
                             sumsqs[:, is_idx].sum(axis=1), count_is)
        sr_oos = _sharpe_like(sums[:, oos_idx].sum(axis=1),
                              sumsqs[:, oos_idx].sum(axis=1), count_oos)
        best = int(np.argmax(sr_is))
        # Relative rank of the IS winner among all configs OOS, in (0, 1).
        rank = float(np.sum(sr_oos <= sr_oos[best]))
        omega = rank / (m + 1.0)
        lambdas[i] = math.log(omega / (1.0 - omega))
        is_perf[i] = sr_is[best]
        oos_perf[i] = sr_oos[best]

    pbo = float(np.mean(lambdas <= 0.0))
    if np.std(is_perf) > 1e-12:
        slope, intercept = np.polyfit(is_perf, oos_perf, 1)
    else:
        slope, intercept = float("nan"), float("nan")
    return PBOResult(pbo, len(combos), lambdas, float(slope), float(intercept),
                     float(np.mean(oos_perf < 0.0)), n_splits)
