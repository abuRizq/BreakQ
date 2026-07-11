"""Descriptive market-regime labelling for the temporal suite.

Labels each timestamp of the evaluated history with a volatility state (the
cross-symbol median NATR vs its full-sample median) x a trend state (share of
symbols above their EMA-200).  The inputs are the *enriched* frames whose
feature columns are themselves causal; the full-sample median split is a
DESCRIPTIVE partition of already-realized results (a diagnostic axis, never a
signal input), so the no-lookahead invariant is untouched.
"""
from __future__ import annotations

from typing import NamedTuple

import numpy as np
import pandas as pd

REGIME_LABELS = ("hi_vol_up", "hi_vol_down", "lo_vol_up", "lo_vol_down")


def label_regimes(enriched: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Per-timestamp regime labels from a universe of enriched frames.

    Returns a DataFrame indexed by the union of timestamps with columns
    ``vol_regime`` (hi/lo), ``trend_regime`` (up/down) and ``label``.
    """
    natr_cols, trend_cols = {}, {}
    for sym, df in enriched.items():
        if "natr" not in df.columns or "ema_trend" not in df.columns:
            continue
        natr_cols[sym] = df["natr"]
        trend_cols[sym] = (df["close"] >= df["ema_trend"]).astype(float)
    if not natr_cols:
        return pd.DataFrame(columns=["vol_regime", "trend_regime", "label"])

    natr = pd.DataFrame(natr_cols).median(axis=1)
    up_share = pd.DataFrame(trend_cols).mean(axis=1)
    vol_split = float(natr.median())

    vol = np.where(natr >= vol_split, "hi_vol", "lo_vol")
    trend = np.where(up_share >= 0.5, "up", "down")
    out = pd.DataFrame({"vol_regime": vol, "trend_regime": trend}, index=natr.index)
    out["label"] = out["vol_regime"] + "_" + out["trend_regime"]
    return out.sort_index()


class RegimeStat(NamedTuple):
    label: str
    share: float          # fraction of evaluated bars in this regime
    sharpe: float         # per-bar Sharpe of the portfolio returns in-regime
    mean_return: float
    n_bars: int


def regime_stats(returns: pd.Series, labels: pd.DataFrame) -> list[RegimeStat]:
    """Portfolio per-bar returns broken down by regime label."""
    if returns.empty or labels.empty:
        return []
    joined = pd.DataFrame({"ret": returns}).join(labels["label"], how="inner").dropna()
    total = len(joined)
    out: list[RegimeStat] = []
    for label, grp in joined.groupby("label"):
        r = grp["ret"].to_numpy()
        sd = float(np.std(r, ddof=1)) if r.size > 1 else 0.0
        sharpe = float(np.mean(r)) / sd if sd > 0 else float("nan")
        out.append(RegimeStat(str(label), r.size / total if total else 0.0,
                              sharpe, float(np.mean(r)), int(r.size)))
    out.sort(key=lambda s: -s.share)
    return out
