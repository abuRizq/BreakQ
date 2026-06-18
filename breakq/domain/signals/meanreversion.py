"""Bollinger-band + RSI mean reversion, regime- and trend-gated.

The companion philosophy to the Donchian *breakout* (which trades the
continuation of an expansion).  Mean reversion trades the *snap-back* of a
short-term dislocation toward a moving mean, on the premise that price
oscillates around value when no strong trend is in control.

Long: the close pierces *below* the lower Bollinger band (a stretched,
oversold dislocation), confirmed by an oversold RSI, in a *non-trending*
regime (ADX at/under ``adx_max`` — mean reversion fails catastrophically in
strong trends, the classic "catching a falling knife"), and — when the trend
filter is on — only while price is still above the long-term EMA-200 (buy
dips *within* an uptrend, never a structural breakdown).  Setups dislocated
further than ``max_stretch_atr`` ATRs beyond the band are rejected as likely
regime breaks rather than noise.  Short is the mirror image.

Strict causality: the bands at bar ``i`` are a function of closes <= ``i``
only (a rolling SMA/std that *includes* the current close, which is the
standard, self-consistent outlier test and never references the future), and
all shared features (EMA-200, ATR, ADX, RSI) are already causal.  This is
covered by ``test_no_lookahead_for_all_strategies``.
"""
from __future__ import annotations

import pandas as pd

from breakq.domain.indicators import bollinger
from .base import Strategy, clip01, hump, nz, sig01


class MeanReversion(Strategy):
    name = "mean_reversion"
    DEFAULTS = {
        "lookback": 20,             # Bollinger basis: SMA + std window
        "bb_k": 2.0,                # band half-width in standard deviations
        "rsi_oversold": 35.0,       # long requires RSI <= this (momentum exhaustion)
        "rsi_overbought": 65.0,     # short requires RSI >= this
        "adx_max": 30.0,            # only revert in non-trending regimes (ADX <= this)
        "use_trend_filter": True,   # align reversion with the EMA-200 trend
        # reject knife-catches: dislocations further than this many ATRs beyond
        # the band are likely regime breaks, not noise (large value = off,
        # mirroring breakout's max_width_atr convention).
        "max_stretch_atr": 99.0,
    }

    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        p = self.p
        c = fdf["close"]
        bb = bollinger(c, int(p["lookback"]), float(p["bb_k"]))
        upper, lower, mid = bb["upper"], bb["lower"], bb["mid"]
        fdf["mr_upper"] = upper
        fdf["mr_lower"] = lower
        fdf["mr_mid"] = mid

        atr_s = fdf["atr"]
        atr_safe = atr_s.where(atr_s > 0)
        # how far the close pierces *beyond* the band, in ATRs (>0 when outside)
        long_stretch = (lower - c) / atr_safe
        short_stretch = (c - upper) / atr_safe
        fdf["mr_long_stretch"] = long_stretch
        fdf["mr_short_stretch"] = short_stretch

        adx = fdf["adx"]
        rsi = fdf["rsi"]
        regime_ok = adx <= float(p["adx_max"])
        max_stretch = float(p["max_stretch_atr"])
        long_not_knife = long_stretch <= max_stretch
        short_not_knife = short_stretch <= max_stretch

        if p["use_trend_filter"]:
            trend_l = c > fdf["ema_trend"]   # buy dips *within* an uptrend
            trend_s = c < fdf["ema_trend"]   # sell rips *within* a downtrend
        else:
            trend_l = trend_s = pd.Series(True, index=fdf.index)

        long_raw = (c < lower) & (rsi <= float(p["rsi_oversold"]))
        short_raw = (c > upper) & (rsi >= float(p["rsi_overbought"]))

        long_mask = self._fresh(long_raw) & regime_ok & long_not_knife & trend_l
        short_mask = self._fresh(short_raw) & regime_ok & short_not_knife & trend_s
        return long_mask, short_mask, fdf

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        atr_v = nz(row["atr"])
        if atr_v <= 0:
            return {"trend": 0.0, "velocity": 0.0, "volume": 0.0, "quality": 0.0, "structure": 0.0}
        close = nz(row["close"])
        mid = nz(row["mr_mid"])
        stretch = nz(row["mr_long_stretch"]) if s == 1 else nz(row["mr_short_stretch"])
        # reversion room back to the mean, in ATRs (the snap-back on the table)
        room = s * (mid - close) / atr_v
        return {
            # reversion aligned with the larger trend (dip within an uptrend /
            # rip within a downtrend) is higher quality
            "trend": sig01(s * (close - nz(row["ema_trend"])) / (3.0 * atr_v)),
            # mean reversion favours NON-trending regimes: invert ADX so a quiet,
            # range-bound tape scores high and a strong trend scores ~0
            "velocity": clip01((30.0 - nz(row["adx"])) / 30.0),
            # a high-volume flush often marks capitulation / exhaustion -> a
            # higher-quality reversal point
            "volume": clip01(nz(row["vol_z"]) / 3.0),
            # best entries pierce the band decisively (~1 ATR) but are not a
            # runaway falling knife
            "quality": hump(stretch, 1.0, 0.75),
            # more room back to the mean = a larger expected snap-back
            "structure": clip01(room / 4.0),
        }
