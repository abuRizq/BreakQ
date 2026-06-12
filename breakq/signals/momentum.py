"""Momentum continuation: EMA-stack trend, pullback to the mid EMA, then a
resumption trigger.

Long: EMA8 > EMA21 > EMA50 with price above EMA200, ADX confirming an
established trend, a recent pullback that tagged the EMA21 zone, RSI inside
a healthy continuation band, and the trigger bar closing above the prior
bar's high. Short is the mirror image.
"""
from __future__ import annotations

import pandas as pd

from ..indicators import ema
from .base import Strategy, clip01, hump, nz


class MomentumPullback(Strategy):
    name = "momentum"
    DEFAULTS = {
        "ema_fast": 8,
        "ema_mid": 21,
        "ema_slow": 50,
        "adx_min": 20,
        "pullback_atr": 0.5,
        "pullback_window": 6,
        "rsi_long": (40.0, 75.0),
        "rsi_short": (25.0, 60.0),
        "use_trend_filter": True,
    }

    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        p = self.p
        h, l, c = fdf["high"], fdf["low"], fdf["close"]
        atr_s = fdf["atr"]
        ef = ema(c, int(p["ema_fast"]))
        em = ema(c, int(p["ema_mid"]))
        es = ema(c, int(p["ema_slow"]))
        fdf["mo_ef"], fdf["mo_em"], fdf["mo_es"] = ef, em, es

        if p["use_trend_filter"]:
            regime_l = c > fdf["ema_trend"]
            regime_s = c < fdf["ema_trend"]
        else:
            regime_l = regime_s = pd.Series(True, index=fdf.index)
        stack_l = (ef > em) & (em > es) & regime_l
        stack_s = (ef < em) & (em < es) & regime_s

        w = int(p["pullback_window"])
        pb = float(p["pullback_atr"])
        touch_l = l <= em + pb * atr_s
        touch_s = h >= em - pb * atr_s
        recent_l = touch_l.shift(1, fill_value=False).astype(float).rolling(w, min_periods=1).max() > 0
        recent_s = touch_s.shift(1, fill_value=False).astype(float).rolling(w, min_periods=1).max() > 0
        # closest approach of the pullback to the mid EMA, in ATRs
        fdf["mo_pb_l"] = ((l - em) / atr_s.where(atr_s > 0)).shift(1).rolling(w, min_periods=1).min()
        fdf["mo_pb_s"] = ((em - h) / atr_s.where(atr_s > 0)).shift(1).rolling(w, min_periods=1).min()

        trig_l = c > h.shift(1)
        trig_s = c < l.shift(1)
        rsi_s = fdf["rsi"]
        rlo, rhi = p["rsi_long"]
        slo, shi = p["rsi_short"]
        adx_ok = fdf["adx"] >= float(p["adx_min"])

        long_mask = self._fresh(stack_l & recent_l & trig_l & rsi_s.between(rlo, rhi) & adx_ok)
        short_mask = self._fresh(stack_s & recent_s & trig_s & rsi_s.between(slo, shi) & adx_ok)
        return long_mask, short_mask, fdf

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        atr_v = nz(row["atr"])
        if atr_v <= 0:
            return {"trend": 0.0, "momentum": 0.0, "volume": 0.0, "quality": 0.0, "structure": 0.0}
        rlo, rhi = self.p["rsi_long"] if s == 1 else self.p["rsi_short"]
        mid_band = (rlo + rhi) / 2.0
        half_band = (rhi - rlo) / 2.0
        pb = nz(row["mo_pb_l"] if s == 1 else row["mo_pb_s"], default=5.0)
        return {
            "trend": clip01(s * (nz(row["mo_ef"]) - nz(row["mo_es"])) / (2.0 * atr_v)),
            "momentum": clip01((nz(row["adx"]) - 15.0) / 30.0),
            "volume": clip01((nz(row["vol_z"]) + 1.0) / 3.0),
            "quality": clip01(1.0 - abs(nz(row["rsi"], 50.0) - mid_band) / half_band),
            # ideal pullback kisses the mid EMA (distance ~0 ATRs)
            "structure": hump(pb, 0.0, 1.0),
        }
