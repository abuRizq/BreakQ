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

import math

import pandas as pd

from breakq.domain.indicators import bollinger
from breakq.domain.narration.diagnostics import GateCheck
from .base import Strategy, clip01, hump, nz, sig01


def _fx(x) -> str:
    """NaN-safe price formatting for gate narration."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "n/a"
    return f"{x:,.6g}" if math.isfinite(x) else "n/a"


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

    def explain(self, fdf: pd.DataFrame, i: int, direction: str) -> list:
        """Scalar re-evaluation of every compute() gate at bar *i* for the
        narration layer; ``all(c.passed) == mask.iloc[i]`` (NaN-comparison
        semantics match the vectorized masks) — covered by tests."""
        p = self.p
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        c = float(row["close"])
        band = float(row["mr_lower"]) if s == 1 else float(row["mr_upper"])
        band_name = "lower band" if s == 1 else "upper band"
        rsi = float(row["rsi"])
        rsi_lim = float(p["rsi_oversold"]) if s == 1 else float(p["rsi_overbought"])
        checks: list[GateCheck] = []

        # (1) dislocation: the close must pierce beyond the Bollinger band.
        pierced = (c < band) if s == 1 else (c > band)
        checks.append(GateCheck(
            "band_pierce", f"Bollinger {band_name} pierce", bool(pierced),
            (f"close {_fx(c)} pierced the {band_name} {_fx(band)}: a stretched "
             "dislocation from value" if pierced else
             f"close {_fx(c)} is inside the {band_name} {_fx(band)}: no "
             "dislocation to revert"),
            value=c, threshold=band if math.isfinite(band) else None))

        # (2) momentum exhaustion: RSI must confirm the stretch.
        exhausted = (rsi <= rsi_lim) if s == 1 else (rsi >= rsi_lim)
        rel = "≤" if s == 1 else "≥"
        state = "oversold" if s == 1 else "overbought"
        checks.append(GateCheck(
            "rsi", "RSI exhaustion", bool(exhausted),
            (f"RSI {_fx(rsi)} {rel} {_fx(rsi_lim)}: momentum {state} — the move "
             "is exhausted" if exhausted else
             f"RSI {_fx(rsi)} is not {state} (needs {rel} {_fx(rsi_lim)}): the "
             "move still has momentum behind it"),
            value=rsi, threshold=rsi_lim))

        # (3) freshness on the COMBINED raw condition (pierce AND rsi).
        if i > 0:
            prev = fdf.iloc[i - 1]
            c_p = float(prev["close"])
            band_p = (float(prev["mr_lower"]) if s == 1
                      else float(prev["mr_upper"]))
            rsi_p = float(prev["rsi"])
            already = (((c_p < band_p) and (rsi_p <= rsi_lim)) if s == 1
                       else ((c_p > band_p) and (rsi_p >= rsi_lim)))
        else:
            already = False
        checks.append(GateCheck(
            "fresh", "fresh trigger", not already,
            ("first bar of this dislocation — the trigger bar" if not already
             else "the same dislocation already fired on the prior bar; one "
                  "stretch, one trade")))

        # (4) regime: mean reversion only in a NON-trending tape.
        adx = float(row["adx"])
        adx_max = float(p["adx_max"])
        calm = adx <= adx_max
        checks.append(GateCheck(
            "regime", "non-trending regime (ADX)", bool(calm),
            (f"ADX {_fx(adx)} ≤ {_fx(adx_max)}: no strong trend in control — "
             "price is free to oscillate back to value" if calm else
             f"ADX {_fx(adx)} > {_fx(adx_max)}: a strong trend is in control — "
             "reverting into it is catching a falling knife"),
            value=adx, threshold=adx_max))

        # (5) knife-catch guard: the stretch beyond the band, in ATRs.
        stretch = (float(row["mr_long_stretch"]) if s == 1
                   else float(row["mr_short_stretch"]))
        max_st = float(p["max_stretch_atr"])
        checks.append(GateCheck(
            "stretch", "knife-catch guard", bool(stretch <= max_st),
            (f"stretch beyond the band {_fx(stretch)} ATR ≤ {_fx(max_st)}: a "
             "tradable dislocation, not a regime break" if stretch <= max_st
             else f"stretch {_fx(stretch)} ATR > {_fx(max_st)}: too far beyond "
                  "the band — this looks like a regime break, not noise"
             if math.isfinite(stretch) else
             "stretch unavailable (ATR or band not defined at this bar)"),
            value=stretch if math.isfinite(stretch) else None,
            threshold=max_st))

        # (6) trend alignment (only when the EMA-200 filter is on).
        if p["use_trend_filter"]:
            ema = float(row["ema_trend"])
            aligned = (c > ema) if s == 1 else (c < ema)
            side = ("buying a dip within an uptrend" if s == 1
                    else "selling a rip within a downtrend")
            checks.append(GateCheck(
                "trend", "EMA-200 alignment", bool(aligned),
                (f"close {_fx(c)} on the right side of the EMA-200 {_fx(ema)}: "
                 f"{side}" if aligned else
                 f"close {_fx(c)} on the wrong side of the EMA-200 {_fx(ema)}: "
                 "this would fight the structural trend, not trade a dip"),
                value=c, threshold=ema if math.isfinite(ema) else None))
        return checks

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
