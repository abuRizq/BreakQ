"""Shared feature computation applied once per (symbol, dataframe).

Strategies receive the enriched frame and add their own prefixed columns.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from breakq.domain.indicators import adx_di, atr, ema, percentile_rank, rsi, zscore

FEATURE_COLUMNS = [
    "ema_trend", "atr", "adx", "plus_di", "minus_di",
    "rsi", "vol_z", "natr", "natr_rank", "rs_mom",
]


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    h, l, c, v = out["high"], out["low"], out["close"], out["volume"]
    out["ema_trend"] = ema(c, 200)
    out["atr"] = atr(h, l, c, 14)
    dmi = adx_di(h, l, c, 14)
    out["adx"] = dmi["adx"]
    out["plus_di"] = dmi["plus_di"]
    out["minus_di"] = dmi["minus_di"]
    out["rsi"] = rsi(c, 14)
    out["vol_z"] = zscore(v, 50)
    out["natr"] = out["atr"] / c
    out["natr_rank"] = percentile_rank(out["natr"], 100)
    # risk-adjusted velocity for cross-sectional relative-strength ranking
    ret = c.pct_change()
    denom = ret.rolling(63).std(ddof=0) * np.sqrt(63)
    out["rs_mom"] = c.pct_change(63) / denom.where(denom > 0)
    return out
