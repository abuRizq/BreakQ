"""Block bootstraps for dependent data.

- **Stationary bootstrap** (Politis & Romano 1994): resampled blocks with
  geometric lengths and wrap-around — stationarity-preserving, the default
  everywhere the validation stack needs a CI or a null distribution on a
  time series (per-bar returns are autocorrelated; an IID bootstrap
  understates uncertainty).
- **Circular block bootstrap**: fixed-length wrap-around blocks.
- **Automatic block length** (Politis & White 2004, with the Patton-Politis-
  White 2009 correction): flat-top-kernel plug-in estimate of the optimal
  mean block length.

Index generators yield batches so a 5000-resample run over a 10k-bar series
never materializes the full (B, n) index matrix.  Everything is driven by a
caller-supplied ``numpy.random.Generator`` — determinism is the caller's seed
discipline.
"""
from __future__ import annotations

import math
from typing import Callable, Iterator, NamedTuple

import numpy as np


# ── automatic block length (Politis-White 2004 / PPW 2009) ───────────────────

class BlockLengths(NamedTuple):
    stationary: float   # optimal *mean* block length for the stationary bootstrap
    circular: float     # optimal block length for the circular block bootstrap


def politis_white_block_length(x) -> BlockLengths:
    """Automatic block-length selection.  Falls back to ``n ** (1/3)`` when the
    correlogram is too short/degenerate to estimate."""
    x = np.asarray(x, dtype=float).ravel()
    x = x[np.isfinite(x)]
    n = x.size
    fallback = max(1.0, float(n) ** (1.0 / 3.0)) if n else 1.0
    if n < 30 or float(np.std(x)) <= 0.0:
        return BlockLengths(fallback, fallback)

    xd = x - x.mean()
    kn = max(5, int(math.ceil(math.log10(n))))
    m_max = int(math.ceil(math.sqrt(n))) + kn
    b_max = math.ceil(min(3.0 * math.sqrt(n), n / 3.0))

    # Sample autocorrelations up to m_max (biased autocovariances, /n).
    var = float(np.dot(xd, xd)) / n
    acov = np.empty(m_max + 1)
    for k in range(m_max + 1):
        acov[k] = float(np.dot(xd[: n - k], xd[k:])) / n
    rho = acov / var

    # m_hat: first lag from which the next `kn` autocorrelations are all
    # inside the +/- c*sqrt(log10(n)/n) band (PPW 2009 rule, c = 2).
    band = 2.0 * math.sqrt(math.log10(n) / n)
    insig = np.abs(rho[1:]) < band          # lags 1..m_max
    m_hat = m_max
    for m in range(0, m_max - kn + 1):
        if insig[m : m + kn].all():
            m_hat = max(m, 1)
            break
    big_m = min(2 * m_hat, m_max)

    # Flat-top (trapezoidal) kernel weights over |k| <= M.
    k = np.arange(1, big_m + 1)
    s = k / big_m
    lam = np.where(s <= 0.5, 1.0, 2.0 * (1.0 - s))
    lam = np.clip(lam, 0.0, 1.0)

    g_hat = 2.0 * float(np.sum(lam * k * acov[1 : big_m + 1]))
    sigma2 = acov[0] + 2.0 * float(np.sum(lam * acov[1 : big_m + 1]))
    if sigma2 <= 0.0 or not math.isfinite(g_hat):
        return BlockLengths(fallback, fallback)
    d_sb = 2.0 * sigma2 * sigma2
    d_cb = (4.0 / 3.0) * sigma2 * sigma2

    def _b(d: float) -> float:
        if d <= 0.0:
            return fallback
        b = ((2.0 * g_hat * g_hat) / d) ** (1.0 / 3.0) * n ** (1.0 / 3.0)
        if not math.isfinite(b) or b <= 0.0:
            return fallback
        return float(min(max(b, 1.0), b_max))

    return BlockLengths(_b(d_sb), _b(d_cb))


# ── index generators ─────────────────────────────────────────────────────────

def stationary_bootstrap_indices(n: int, mean_block: float,
                                 rng: np.random.Generator) -> np.ndarray:
    """One stationary-bootstrap resample: an index array of length ``n`` built
    from wrap-around blocks with Geometric(1/mean_block) lengths."""
    p = 1.0 / max(1.0, float(mean_block))
    # Draw generously more blocks than expected, then trim.
    est_blocks = max(4, int(math.ceil(n * p * 2)) + 4)
    out = np.empty(0, dtype=np.int64)
    while out.size < n:
        lengths = rng.geometric(p, size=est_blocks)
        starts = rng.integers(0, n, size=est_blocks)
        pieces = [
            (start + np.arange(length)) % n
            for start, length in zip(starts, lengths)
        ]
        out = np.concatenate([out, *pieces]) if pieces else out
    return out[:n]


def iter_stationary_bootstrap_indices(
    n: int, n_boot: int, mean_block: float, rng: np.random.Generator,
    batch_size: int = 64,
) -> Iterator[np.ndarray]:
    """Yield stationary-bootstrap index batches of shape (b, n).

    Callers that need the SAME resamples across several series (Reality Check
    / SPA require identical time-resampling for every candidate) iterate this
    once and index each series with the same rows.
    """
    done = 0
    while done < n_boot:
        b = min(batch_size, n_boot - done)
        batch = np.stack([stationary_bootstrap_indices(n, mean_block, rng)
                          for _ in range(b)])
        yield batch
        done += b


def circular_block_indices(n: int, block: int,
                           rng: np.random.Generator) -> np.ndarray:
    """One circular-block-bootstrap resample (fixed block length, wrap-around)."""
    block = max(1, int(block))
    n_blocks = int(math.ceil(n / block))
    starts = rng.integers(0, n, size=n_blocks)
    idx = (starts[:, None] + np.arange(block)[None, :]) % n
    return idx.ravel()[:n]


# ── statistic-level helpers ──────────────────────────────────────────────────

def stationary_bootstrap_stat(
    x, stat_fn: Callable[[np.ndarray], float], n_boot: int,
    rng: np.random.Generator, mean_block: float | None = None,
    batch_size: int = 64,
) -> np.ndarray:
    """Bootstrap distribution of ``stat_fn`` over stationary resamples of x."""
    x = np.asarray(x, dtype=float).ravel()
    x = x[np.isfinite(x)]
    n = x.size
    if n < 3 or n_boot <= 0:
        return np.empty(0)
    if mean_block is None:
        mean_block = politis_white_block_length(x).stationary
    out = np.empty(n_boot)
    pos = 0
    for batch in iter_stationary_bootstrap_indices(n, n_boot, mean_block, rng,
                                                   batch_size=batch_size):
        for row in batch:
            out[pos] = stat_fn(x[row])
            pos += 1
    return out


class BootstrapCI(NamedTuple):
    lo: float
    hi: float
    dist_mean: float
    dist_std: float
    n_boot: int


def percentile_ci(dist: np.ndarray, alpha: float = 0.05) -> BootstrapCI:
    """Two-sided percentile CI from a bootstrap distribution."""
    d = np.asarray(dist, dtype=float)
    d = d[np.isfinite(d)]
    if d.size == 0:
        nan = float("nan")
        return BootstrapCI(nan, nan, nan, nan, 0)
    lo, hi = np.percentile(d, [100.0 * alpha / 2.0, 100.0 * (1.0 - alpha / 2.0)])
    return BootstrapCI(float(lo), float(hi), float(d.mean()),
                       float(d.std(ddof=1)) if d.size > 1 else 0.0, int(d.size))
