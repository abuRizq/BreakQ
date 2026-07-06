"""Overextension mean-reversion / exhaustion snap-back (Family D).

Pre-registered hypothesis (docs/portfolio-campaign/00-preregistration.md):
in a NON-trending regime, statistically extreme extension from the local
mean reverts. Structurally inverse to the continuation families — it
monetizes the chop that bleeds them.

Short: the first close above the ``bb_k``-sigma Bollinger upper band, with
the close stretched >= ``stretch_atr_min`` ATRs above the ``mean_n``-EMA,
RSI >= ``rsi_hi``, and ADX < ``adx_max`` (calm regime). Long is the mirror
image. Strictly causal: bar *i* uses bars <= *i* only.
"""
from __future__ import annotations

import math

import pandas as pd

from breakq.domain.indicators import bollinger, ema
from breakq.domain.narration.diagnostics import GateCheck
from .base import Strategy, clip01, hump, nz


def _fx(x) -> str:
    """NaN-safe number formatting for gate narration."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "n/a"
    return f"{x:,.6g}" if math.isfinite(x) else "n/a"


class SnapBack(Strategy):
    name = "snapback"
    DEFAULTS = {
        "bb_n": 20,
        "bb_k": 2.5,
        "mean_n": 20,
        "stretch_atr_min": 2.0,
        "rsi_hi": 75.0,
        "rsi_lo": 25.0,
        "adx_max": 25.0,
    }

    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        p = self.p
        c = fdf["close"]

        bb = bollinger(c, int(p["bb_n"]), float(p["bb_k"]))
        mean = ema(c, int(p["mean_n"]))
        atr_s = fdf["atr"]
        stretch = (c - mean) / atr_s.where(atr_s > 0)

        fdf["sb_up"] = bb["upper"]
        fdf["sb_dn"] = bb["lower"]
        fdf["sb_mean"] = mean
        fdf["sb_stretch"] = stretch

        calm = fdf["adx"] < float(p["adx_max"])
        min_st = float(p["stretch_atr_min"])

        short_mask = (self._fresh(c > fdf["sb_up"])
                      & (stretch >= min_st)
                      & (fdf["rsi"] >= float(p["rsi_hi"]))
                      & calm)
        long_mask = (self._fresh(c < fdf["sb_dn"])
                     & (-stretch >= min_st)
                     & (fdf["rsi"] <= float(p["rsi_lo"]))
                     & calm)
        return long_mask, short_mask, fdf

    def explain(self, fdf: pd.DataFrame, i: int, direction: str) -> list:
        p = self.p
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1          # s=1 fades a plunge (long)
        c = float(row["close"])
        band = float(row["sb_dn"]) if s == 1 else float(row["sb_up"])
        bb_k = float(p["bb_k"])
        checks: list[GateCheck] = []

        # (1) band pierce: the close beyond the k-sigma envelope.
        pierced = (c < band) if s == 1 else (c > band)
        side = "lower" if s == 1 else "upper"
        checks.append(GateCheck(
            "band_pierce", f"{_fx(bb_k)}σ band pierce", bool(pierced),
            (f"close {_fx(c)} pierced the {_fx(bb_k)}σ {side} band {_fx(band)}: "
             "a statistical extreme" if pierced else
             f"close {_fx(c)} has not pierced the {_fx(bb_k)}σ {side} band "
             f"{_fx(band)}: no extreme to fade"),
            value=c, threshold=band if math.isfinite(band) else None))

        # (2) freshness: only the first bar beyond the band may fire.
        if i > 0:
            prev = fdf.iloc[i - 1]
            band_prev = float(prev["sb_dn"]) if s == 1 else float(prev["sb_up"])
            c_prev = float(prev["close"])
            already = (c_prev < band_prev) if s == 1 else (c_prev > band_prev)
        else:
            already = False
        checks.append(GateCheck(
            "fresh", "fresh extreme", not already,
            ("first bar beyond the band — the exhaustion bar"
             if not already else
             "the band was already pierced on the prior bar; an exhaustion "
             "fires once, and that bar has passed")))

        # (3) stretch: distance from the local mean, in ATRs.
        stretch = float(row["sb_stretch"])
        min_st = float(p["stretch_atr_min"])
        far = (-stretch >= min_st) if s == 1 else (stretch >= min_st)
        signed = -stretch if s == 1 else stretch
        checks.append(GateCheck(
            "stretch", "stretch from the mean", bool(far),
            (f"close is {_fx(signed)} ATR beyond the {int(p['mean_n'])}-EMA "
             f"(≥ {_fx(min_st)}): a rubber band worth fading" if far else
             f"close is only {_fx(signed)} ATR from the {int(p['mean_n'])}-EMA "
             f"(< {_fx(min_st)}): not stretched enough to snap"),
            value=signed if math.isfinite(signed) else None, threshold=min_st))

        # (4) oscillator extreme: RSI confirms exhaustion.
        rsi = float(row["rsi"])
        rsi_thr = float(p["rsi_lo"]) if s == 1 else float(p["rsi_hi"])
        exhausted = (rsi <= rsi_thr) if s == 1 else (rsi >= rsi_thr)
        rel = "≤" if s == 1 else "≥"
        checks.append(GateCheck(
            "rsi", "oscillator exhaustion", bool(exhausted),
            (f"RSI {_fx(rsi)} {rel} {_fx(rsi_thr)}: momentum is exhausted"
             if exhausted else
             f"RSI {_fx(rsi)} is not {rel} {_fx(rsi_thr)}: the move still has "
             "momentum — fading it is knife-catching"),
            value=rsi if math.isfinite(rsi) else None, threshold=rsi_thr))

        # (5) calm regime: mean reversion needs the trend engine OFF.
        adx = float(row["adx"])
        adx_max = float(p["adx_max"])
        calm = adx < adx_max
        checks.append(GateCheck(
            "regime", "calm regime (ADX)", bool(calm),
            (f"ADX {_fx(adx)} < {_fx(adx_max)}: no directional engine behind "
             "the extreme — reversion is the base case" if calm else
             f"ADX {_fx(adx)} ≥ {_fx(adx_max)}: a trending regime — extremes "
             "extend rather than revert"),
            value=adx if math.isfinite(adx) else None, threshold=adx_max))
        return checks

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        atr_v = nz(row["atr"])
        if atr_v <= 0:
            return {"trend": 0.0, "velocity": 0.0, "volume": 0.0,
                    "quality": 0.0, "structure": 0.0}
        # signed stretch in the fade direction (how far the band is pulled)
        signed = (-1 if s == 1 else 1) * nz(row["sb_stretch"])
        rsi = nz(row["rsi"], 50.0)
        return {
            # reversion likes a FLAT primary trend: score peaks when price
            # sits near the EMA-200, decays as a real trend appears
            "trend": hump((nz(row["close"]) - nz(row["ema_trend"])) / atr_v, 0.0, 2.5),
            # inverted regime energy: the calmer the tape, the better the fade
            "velocity": clip01((30.0 - nz(row["adx"], 30.0)) / 25.0),
            "volume": clip01(nz(row["vol_z"]) / 3.0),
            # depth of the extension beyond the minimum stretch
            "quality": clip01((signed - 1.5) / 2.0),
            # oscillator extremity in the fade direction
            "structure": clip01(((35.0 - rsi) if s == 1 else (rsi - 65.0)) / 25.0),
        }
