"""Seeded, OHLCV-consistent data transforms (applied worker-side to RAW data).

All transforms return NEW frames (inputs are never mutated) and preserve the
OHLC invariants ``high >= max(open, close) >= min(open, close) >= low > 0`` by
construction.  Determinism: every transform is a pure function of
(data, TransformSpec) — the spec's seed drives a private Generator.

``permute_bars`` is the Masters permutation test's engine: bar *contents* are
shuffled in time while each bar's internal geometry (gap / body / wick
extensions in log space) is preserved, and ONE shared global order drives every
symbol so the cross-sectional structure (which the RS rank and the correlation
governor consume) survives.  A strategy whose edge needs the real temporal
sequence collapses on permuted data; one that merely rides the return
distribution does not — that contrast is the p-value.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .tasks import TransformSpec

_REQUIRED = ("open", "high", "low", "close", "volume")


def apply_transform(data: dict[str, pd.DataFrame],
                    spec: TransformSpec) -> dict[str, pd.DataFrame]:
    fn = _TRANSFORMS.get(spec.name)
    if fn is None:
        raise ValueError(f"unknown transform {spec.name!r}")
    return fn(data, spec)


def _identity(data: dict[str, pd.DataFrame], spec: TransformSpec):
    return data


# ── bar decomposition helpers ────────────────────────────────────────────────

def _decompose(df: pd.DataFrame):
    """Log-space bar geometry: (gap, body, ext_hi, ext_lo) per bar.

    gap_t  = log(open_t / close_{t-1})   (gap_0 = 0)
    body_t = log(close_t / open_t)
    ext_hi = log(high / max(open, close))   >= 0
    ext_lo = log(min(open, close) / low)    >= 0
    """
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    gap = np.zeros(len(df))
    gap[1:] = np.log(o[1:] / c[:-1])
    body = np.log(c / o)
    ext_hi = np.log(h / np.maximum(o, c))
    ext_lo = np.log(np.minimum(o, c) / low)
    return gap, body, np.maximum(ext_hi, 0.0), np.maximum(ext_lo, 0.0)


def _rebuild(index: pd.DatetimeIndex, anchor_close: float, gap: np.ndarray,
             body: np.ndarray, ext_hi: np.ndarray, ext_lo: np.ndarray,
             volume: np.ndarray) -> pd.DataFrame:
    """Reconstruct an OHLCV frame from permuted bar geometry (invariant-safe)."""
    n = len(index)
    # close_t depends on close_{t-1} through the gap, so the whole chain is one
    # cumulative sum in log space: log_c[t] = log(anchor) + cumsum(gap + body).
    log_c = np.log(anchor_close) + np.cumsum(gap + body)
    log_o = log_c - body
    o = np.exp(log_o)
    c = np.exp(log_c)
    hi = np.maximum(o, c) * np.exp(ext_hi)
    lo = np.minimum(o, c) * np.exp(-ext_lo)
    return pd.DataFrame(
        {"open": o, "high": hi, "low": lo, "close": c, "volume": volume},
        index=index,
    )


def _permute_bars(data: dict[str, pd.DataFrame], spec: TransformSpec):
    """Shared-order bar permutation (see module docstring).

    One global permutation of the union timestamp axis is drawn; each symbol's
    bars are re-ordered by that global order restricted to the timestamps the
    symbol actually has — common timestamps move together across symbols.
    The first bar of each symbol anchors the price level (gap_0 stays 0).
    """
    rng = np.random.default_rng(spec.seed)
    union = sorted(set().union(*(set(df.index) for df in data.values())))
    order = rng.permutation(len(union))
    global_rank = {ts: r for ts, r in zip(union, order)}

    out = {}
    for sym, df in data.items():
        n = len(df)
        if n < 3:
            out[sym] = df
            continue
        gap, body, ext_hi, ext_lo = _decompose(df)
        vol = df["volume"].to_numpy(dtype=float)
        # Permute bars 1..n-1 (bar 0 anchors); order by the global rank of each
        # bar's own timestamp.
        tail = np.arange(1, n)
        ranks = np.asarray([global_rank[ts] for ts in df.index[1:]])
        perm = tail[np.argsort(ranks, kind="stable")]
        idx0 = np.concatenate([[0], perm])
        out[sym] = _rebuild(df.index, float(df["close"].iloc[0]),
                            np.concatenate([[0.0], gap[perm]]),
                            body[idx0], ext_hi[idx0], ext_lo[idx0], vol[idx0])
    return out


def _noise(data: dict[str, pd.DataFrame], spec: TransformSpec):
    """In-envelope OHLC jitter: each price is nudged by up to +/- noise_frac of
    the bar's true range; ordering invariants restored by construction."""
    params = spec.param_dict()
    frac = float(params.get("noise_frac", 0.25))
    rng = np.random.default_rng(spec.seed)
    out = {}
    for sym, df in data.items():
        o = df["open"].to_numpy(dtype=float).copy()
        h = df["high"].to_numpy(dtype=float).copy()
        low = df["low"].to_numpy(dtype=float).copy()
        c = df["close"].to_numpy(dtype=float).copy()
        rng_width = np.maximum(h - low, 1e-12)
        jitter = rng.uniform(-frac, frac, size=(4, len(df))) * rng_width
        o2 = np.maximum(o + jitter[0], 1e-9)
        c2 = np.maximum(c + jitter[1], 1e-9)
        h2 = h + np.abs(jitter[2])
        l2 = np.maximum(low - np.abs(jitter[3]), 1e-9)
        h2 = np.maximum.reduce([h2, o2, c2])
        l2 = np.minimum.reduce([l2, o2, c2])
        ndf = df.copy()
        ndf["open"], ndf["high"], ndf["low"], ndf["close"] = o2, h2, l2, c2
        out[sym] = ndf
    return out


def _drop_bars(data: dict[str, pd.DataFrame], spec: TransformSpec):
    """Randomly drop a share of each symbol's bars (feed-gap resilience)."""
    params = spec.param_dict()
    frac = float(params.get("drop_frac", 0.005))
    rng = np.random.default_rng(spec.seed)
    out = {}
    for sym, df in data.items():
        n = len(df)
        k = int(round(n * frac))
        if k <= 0 or n - k < 10:
            out[sym] = df
            continue
        drop = rng.choice(n, size=k, replace=False)
        keep = np.setdiff1d(np.arange(n), drop)
        out[sym] = df.iloc[keep]
    return out


def _symbol_outage(data: dict[str, pd.DataFrame], spec: TransformSpec):
    """Knock a contiguous span out of ONE symbol (seeded choice of both)."""
    params = spec.param_dict()
    frac = float(params.get("outage_frac", 0.20))
    rng = np.random.default_rng(spec.seed)
    symbols = sorted(data)
    if not symbols:
        return data
    victim = symbols[int(rng.integers(0, len(symbols)))]
    df = data[victim]
    n = len(df)
    span = int(round(n * frac))
    if span <= 0 or n - span < 10:
        return data
    start = int(rng.integers(0, n - span))
    keep = np.concatenate([np.arange(0, start), np.arange(start + span, n)])
    out = dict(data)
    out[victim] = df.iloc[keep]
    return out


_TRANSFORMS = {
    "identity": _identity,
    "permute_bars": _permute_bars,
    "noise": _noise,
    "drop_bars": _drop_bars,
    "symbol_outage": _symbol_outage,
}
