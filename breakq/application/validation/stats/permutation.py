"""Permutation-test machinery (Masters, "Permutation and Randomization Tests
for Trading System Development").

The expensive permutations (full-pipeline re-runs on permuted OHLC data, the
random-entry null) are *executed* by the kernel — this module owns the p-value
arithmetic and the free trade-sequence permutation (reordering realized trade
PnLs to build null distributions of path statistics like max drawdown, which
need no backtests at all).
"""
from __future__ import annotations

from typing import NamedTuple

import numpy as np


def permutation_pvalue(observed: float, null_values, *,
                       alternative: str = "greater") -> float:
    """Exact-style permutation p-value with the +1 correction:
    ``p = (1 + #{null at least as extreme}) / (K + 1)``."""
    nulls = np.asarray(null_values, dtype=float)
    nulls = nulls[np.isfinite(nulls)]
    k = nulls.size
    if k == 0 or not np.isfinite(observed):
        return float("nan")
    if alternative == "greater":
        extreme = int(np.sum(nulls >= observed))
    elif alternative == "less":
        extreme = int(np.sum(nulls <= observed))
    else:
        raise ValueError(f"unknown alternative {alternative!r}")
    return (1.0 + extreme) / (k + 1.0)


def max_drawdown_from_pnls(pnls: np.ndarray) -> float:
    """Max peak-to-trough drawdown of the cumulative PnL path (>= 0)."""
    path = np.cumsum(pnls)
    peak = np.maximum.accumulate(np.maximum(path, 0.0))
    return float(np.max(peak - path)) if path.size else 0.0


def longest_losing_streak(pnls: np.ndarray) -> int:
    streak = best = 0
    for p in pnls:
        streak = streak + 1 if p < 0 else 0
        best = max(best, streak)
    return best


class TradeSequenceNulls(NamedTuple):
    """Null fans from reordering the realized trade sequence.

    The trade *set* is held fixed; only the order is permuted — so these nulls
    answer "is the observed drawdown/streak explained by ordering luck alone?"
    """
    observed_max_dd: float
    dd_percentiles: dict          # {5, 25, 50, 75, 95} of the null max-DD dist
    p_dd: float                   # P(null max-DD >= observed) — LOW means the
                                  # observed ordering was worse than luck
    observed_streak: int
    streak_p95: float
    n_permutations: int


def trade_sequence_nulls(trade_pnls, n_permutations: int,
                         rng: np.random.Generator) -> TradeSequenceNulls:
    pnls = np.asarray(trade_pnls, dtype=float)
    pnls = pnls[np.isfinite(pnls)]
    obs_dd = max_drawdown_from_pnls(pnls)
    obs_streak = longest_losing_streak(pnls)
    if pnls.size < 3 or n_permutations <= 0:
        return TradeSequenceNulls(obs_dd, {}, float("nan"), obs_streak,
                                  float("nan"), 0)
    dds = np.empty(n_permutations)
    streaks = np.empty(n_permutations)
    work = pnls.copy()
    for i in range(n_permutations):
        rng.shuffle(work)
        dds[i] = max_drawdown_from_pnls(work)
        streaks[i] = longest_losing_streak(work)
    pct = {q: float(np.percentile(dds, q)) for q in (5, 25, 50, 75, 95)}
    p_dd = permutation_pvalue(obs_dd, dds, alternative="greater")
    return TradeSequenceNulls(obs_dd, pct, p_dd, obs_streak,
                              float(np.percentile(streaks, 95)), n_permutations)
