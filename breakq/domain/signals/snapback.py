"""Overextension mean-reversion / exhaustion snap-back (Family D).

Pre-registered hypothesis (docs/portfolio-campaign/00-preregistration.md):
in a NON-trending regime, statistically extreme extension from the local
mean reverts. Structurally inverse to the continuation families — it
monetizes the chop that bleeds them.

Short: the first close above the ``bb_k``-sigma Bollinger upper band, with
the close stretched >= ``stretch_atr_min`` ATRs above the ``mean_n``-EMA,
RSI >= ``rsi_hi``, and ADX < ``adx_max`` (calm regime). Long is the mirror
image. Strictly causal: bar *i* uses bars <= *i* only.

Round-2 mechanism variant (docs/portfolio-campaign/10-family-research.md):
``trigger: "reject"`` — Round 1 measured the pierce trigger (entering INTO
the extension) uniformly negative on crypto, so the variant enters WITH the
snap instead: the bar *before* bar *i* closed beyond the band (the
excursion), bar *i* closes back inside it (the confirmed rejection), and the
exhaustion gates (stretch, RSI) are evaluated on the excursion bar — the
extreme being faded — while the calm-regime gates stay on bar *i*. The
default ``"pierce"`` keeps the registered Round-1 mask byte-for-byte.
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
        # Round-1 research gate (10-family-research.md): an alternative
        # calm-regime expression — percentile rank of NATR over the last 100
        # bars must sit at/below this ceiling (>=1.0 = off). Researched as a
        # REPLACEMENT/refinement of adx_max, never as a way to drop the
        # regime control (set adx_max 99 + this < 1 to swap definitions).
        "natr_rank_max": 1.0,
        # Round-2 mechanism variant: "pierce" (registered Round-1 mask,
        # default) or "reject" (fire on the first close back INSIDE the band
        # after an excursion; exhaustion gates read the excursion bar).
        "trigger": "pierce",
    }

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        if self.p["trigger"] not in ("pierce", "reject"):
            raise ValueError(
                f"{self.name}: trigger must be 'pierce' or 'reject', "
                f"got {self.p['trigger']!r}")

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

        if p["trigger"] == "reject":
            # confirmed rejection: prior bar closed beyond the band (the
            # excursion), this bar closes back inside; exhaustion gates read
            # the excursion bar — the extreme being faded.
            c_prev = c.shift(1)
            up_prev, dn_prev = fdf["sb_up"].shift(1), fdf["sb_dn"].shift(1)
            st_prev = stretch.shift(1)
            rsi_prev = fdf["rsi"].shift(1)
            short_mask = ((c_prev > up_prev) & (c <= fdf["sb_up"])
                          & (st_prev >= min_st)
                          & (rsi_prev >= float(p["rsi_hi"]))
                          & calm)
            long_mask = ((c_prev < dn_prev) & (c >= fdf["sb_dn"])
                         & (-st_prev >= min_st)
                         & (rsi_prev <= float(p["rsi_lo"]))
                         & calm)
        else:
            short_mask = (self._fresh(c > fdf["sb_up"])
                          & (stretch >= min_st)
                          & (fdf["rsi"] >= float(p["rsi_hi"]))
                          & calm)
            long_mask = (self._fresh(c < fdf["sb_dn"])
                         & (-stretch >= min_st)
                         & (fdf["rsi"] <= float(p["rsi_lo"]))
                         & calm)
        if float(p["natr_rank_max"]) < 1.0:
            vol_calm = fdf["natr_rank"] <= float(p["natr_rank_max"])
            short_mask &= vol_calm
            long_mask &= vol_calm
        return long_mask, short_mask, fdf

    def explain(self, fdf: pd.DataFrame, i: int, direction: str) -> list:
        p = self.p
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1          # s=1 fades a plunge (long)
        c = float(row["close"])
        band = float(row["sb_dn"]) if s == 1 else float(row["sb_up"])
        bb_k = float(p["bb_k"])
        side = "lower" if s == 1 else "upper"
        min_st = float(p["stretch_atr_min"])
        checks: list[GateCheck] = []

        if p["trigger"] == "reject":
            # (1) excursion: the PRIOR bar closed beyond the band.
            if i > 0:
                prev = fdf.iloc[i - 1]
                band_prev = float(prev["sb_dn"]) if s == 1 else float(prev["sb_up"])
                c_prev = float(prev["close"])
                st_prev = float(prev["sb_stretch"])
                rsi_prev = float(prev["rsi"])
            else:
                band_prev = c_prev = st_prev = rsi_prev = float("nan")
            excursion = (c_prev < band_prev) if s == 1 else (c_prev > band_prev)
            checks.append(GateCheck(
                "excursion", f"{_fx(bb_k)}σ excursion", bool(excursion),
                (f"the prior close {_fx(c_prev)} was beyond the {_fx(bb_k)}σ "
                 f"{side} band {_fx(band_prev)}: an extreme to fade exists"
                 if excursion else
                 f"the prior close {_fx(c_prev)} was not beyond the "
                 f"{_fx(bb_k)}σ {side} band {_fx(band_prev)}: no excursion "
                 "to reject"),
                value=c_prev if math.isfinite(c_prev) else None,
                threshold=band_prev if math.isfinite(band_prev) else None))

            # (2) rejection: this bar closes back inside the band.
            rejected = (c >= band) if s == 1 else (c <= band)
            checks.append(GateCheck(
                "rejection", "confirmed rejection", bool(rejected),
                (f"close {_fx(c)} is back inside the {side} band {_fx(band)}: "
                 "the extreme was rejected — enter with the snap" if rejected
                 else
                 f"close {_fx(c)} is still beyond the {side} band {_fx(band)}: "
                 "the excursion is extending, not rejecting"),
                value=c, threshold=band if math.isfinite(band) else None))

            # (3) stretch at the excursion bar.
            far = (-st_prev >= min_st) if s == 1 else (st_prev >= min_st)
            signed = -st_prev if s == 1 else st_prev
            checks.append(GateCheck(
                "stretch", "stretch at the excursion", bool(far),
                (f"the excursion closed {_fx(signed)} ATR beyond the "
                 f"{int(p['mean_n'])}-EMA (≥ {_fx(min_st)}): a rubber band "
                 "worth fading" if far else
                 f"the excursion closed only {_fx(signed)} ATR from the "
                 f"{int(p['mean_n'])}-EMA (< {_fx(min_st)}): not stretched "
                 "enough to snap"),
                value=signed if math.isfinite(signed) else None,
                threshold=min_st))

            # (4) oscillator extreme at the excursion bar.
            rsi_thr = float(p["rsi_lo"]) if s == 1 else float(p["rsi_hi"])
            exhausted = (rsi_prev <= rsi_thr) if s == 1 else (rsi_prev >= rsi_thr)
            rel = "≤" if s == 1 else "≥"
            checks.append(GateCheck(
                "rsi", "exhaustion at the excursion", bool(exhausted),
                (f"excursion-bar RSI {_fx(rsi_prev)} {rel} {_fx(rsi_thr)}: the "
                 "extreme was exhausted" if exhausted else
                 f"excursion-bar RSI {_fx(rsi_prev)} is not {rel} "
                 f"{_fx(rsi_thr)}: the extreme still had momentum"),
                value=rsi_prev if math.isfinite(rsi_prev) else None,
                threshold=rsi_thr))
        else:
            # (1) band pierce: the close beyond the k-sigma envelope.
            pierced = (c < band) if s == 1 else (c > band)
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

        # (6) volatility-state calm (only when the research gate is on).
        nr_max = float(p["natr_rank_max"])
        if nr_max < 1.0:
            nr = float(row["natr_rank"])
            vol_calm = nr <= nr_max
            checks.append(GateCheck(
                "vol_regime", "calm volatility state", bool(vol_calm),
                (f"NATR percentile {_fx(nr)} ≤ {_fx(nr_max)}: volatility is "
                 "in its calm band — snap-backs revert here" if vol_calm else
                 f"NATR percentile {_fx(nr)} > {_fx(nr_max)}: an expanding "
                 "volatility state — extremes extend rather than revert"),
                value=nr if math.isfinite(nr) else None, threshold=nr_max))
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
