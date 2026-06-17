"""Composite confidence scoring, grading, relative strength, signal assembly."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from breakq.shared.config import DEFAULT_SCORE_WEIGHTS, RiskConfig
from breakq.domain.identity import generate_signal_id
from breakq.domain.models import Signal
from breakq.domain.risk import make_levels
from .base import clip01


def composite(components: dict, weights: dict | None = None) -> float:
    """Weighted mean of [0,1] components, mapped to 0-100. Weights are
    renormalized over the components actually present."""
    w = weights or DEFAULT_SCORE_WEIGHTS
    num = den = 0.0
    for key, value in components.items():
        wk = w.get(key)
        if wk is None or wk <= 0:
            continue
        if value is None or not math.isfinite(float(value)):
            continue
        num += wk * clip01(float(value))
        den += wk
    return 100.0 * num / den if den > 0 else 0.0


def grade(score: float) -> str:
    if score >= 75:
        return "A"
    if score >= 62:
        return "B"
    if score >= 50:
        return "C"
    return "D"


def rs_rank(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Cross-sectional percentile rank of risk-adjusted velocity per bar.

    Returns a DataFrame (index = union of timestamps, columns = symbols)
    with values in (0, 1]. With fewer than two symbols ranking is
    meaningless, so a neutral 0.5 is returned.
    """
    mom = pd.DataFrame({sym: f["rs_mom"] for sym, f in frames.items()})
    if mom.shape[1] < 2:
        return pd.DataFrame(0.5, index=mom.index, columns=mom.columns)
    return mom.rank(axis=1, pct=True)


def rs_component(ranks: pd.DataFrame, symbol: str, ts, direction: str) -> float:
    try:
        r = float(ranks[symbol].get(ts, np.nan))
    except KeyError:
        return 0.5
    if not math.isfinite(r):
        return 0.5
    return r if direction == "long" else 1.0 - r


def build_signal(
    symbol: str,
    timeframe: str,
    strategy_name: str,
    direction: str,
    fdf: pd.DataFrame,
    i: int,
    components: dict,
    risk_cfg: RiskConfig,
    weights: dict | None = None,
) -> Signal:
    row = fdf.iloc[i]
    entry = float(row["close"])
    atr_v = float(row["atr"])
    levels = make_levels(direction, entry, atr_v, risk_cfg)
    score = composite(components, weights)
    return Signal(
        ts=fdf.index[i],
        symbol=symbol,
        timeframe=timeframe,
        strategy=strategy_name,
        direction=direction,
        entry=levels.entry,
        stop=levels.stop,
        targets=levels.targets,
        atr=atr_v,
        score=score,
        grade=grade(score),
        components=dict(components),
        signal_id=generate_signal_id(),
    )
