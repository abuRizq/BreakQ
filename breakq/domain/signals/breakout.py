"""Donchian channel breakout with volume, trend-filter and ADX filters.

Long: first close above the prior N-bar high (channel shifted by one bar so
the current bar cannot define its own breakout level), confirmed by a volume
z-score surge and either an established ADX or a rising one, optionally
gated by the EMA-200 trend filter. Short is the mirror image.
"""
from __future__ import annotations

import pandas as pd

from breakq.domain.indicators import donchian
from .base import Strategy, clip01, hump, nz, sig01


class DonchianBreakout(Strategy):
    name = "breakout"
    DEFAULTS = {
        "lookback": 20,
        "vol_z_min": 0.8,
        "adx_min": 18,
        "use_trend_filter": True,
        # tighter pre-breakout channels store more energy and break more
        # cleanly; reject setups whose Donchian width exceeds this many ATRs
        # (large value = effectively off, preserving legacy behaviour).
        "max_width_atr": 99.0,
    }

    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        p = self.p
        c = fdf["close"]
        dc = donchian(fdf["high"], fdf["low"], int(p["lookback"]))
        hi = dc["upper"].shift(1)
        lo = dc["lower"].shift(1)
        fdf["bo_hi"] = hi
        fdf["bo_lo"] = lo

        adx = fdf["adx"]
        adx_ok = (adx >= p["adx_min"]) | ((adx >= p["adx_min"] - 5) & (adx.diff(3) > 0))
        vol_ok = fdf["vol_z"] >= p["vol_z_min"]
        atr_s = fdf["atr"]
        width_ok = ((hi - lo) / atr_s.where(atr_s > 0)) <= float(p["max_width_atr"])
        if p["use_trend_filter"]:
            trend_l = c > fdf["ema_trend"]
            trend_s = c < fdf["ema_trend"]
        else:
            trend_l = trend_s = pd.Series(True, index=fdf.index)

        long_mask = self._fresh(c > hi) & adx_ok & vol_ok & width_ok & trend_l
        short_mask = self._fresh(c < lo) & adx_ok & vol_ok & width_ok & trend_s
        return long_mask, short_mask, fdf

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        atr_v = nz(row["atr"])
        if atr_v <= 0:
            return {"trend": 0.0, "velocity": 0.0, "volume": 0.0, "quality": 0.0, "structure": 0.0}
        level = nz(row["bo_hi"]) if s == 1 else nz(row["bo_lo"])
        ext = s * (nz(row["close"]) - level) / atr_v
        width = (nz(row["bo_hi"]) - nz(row["bo_lo"])) / atr_v
        return {
            "trend": sig01(s * (nz(row["close"]) - nz(row["ema_trend"])) / (3.0 * atr_v)),
            "velocity": clip01((nz(row["adx"]) - 15.0) / 30.0),
            "volume": clip01(nz(row["vol_z"]) / 3.0),
            # best breakouts close decisively but not over-extended (~0.5 ATR beyond)
            "quality": hump(ext, 0.5, 0.45),
            # tighter pre-breakout channel (in ATRs) = more stored energy
            "structure": clip01((8.0 - width) / 6.0),
        }
