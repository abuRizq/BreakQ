"""Time-series momentum with a cross-sectional tilt (Family C).

Pre-registered hypothesis (docs/portfolio-campaign/00-preregistration.md):
medium-horizon risk-adjusted momentum (the shared 63-bar ``rs_mom`` velocity)
persists; conditioning on an established directional regime (ADX) and the
primary trend (EMA-200) filters false persistence. The cross-sectional
flavor rides the scoring layer's ``rs`` weight — the architecture's native
cross-sectional channel — so this strategy stays a per-symbol mask.

Long: the first bar where rs_mom crosses to >= ``velocity_min``, with
ADX >= ``adx_min`` and close above the EMA-200. Short is the mirror image.
Strictly causal: bar *i* uses bars <= *i* only.
"""
from __future__ import annotations

import math

import pandas as pd

from breakq.domain.indicators import efficiency_ratio
from breakq.domain.narration.diagnostics import GateCheck
from .base import Strategy, clip01, hump, nz, sig01


def _fx(x) -> str:
    """NaN-safe number formatting for gate narration."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "n/a"
    return f"{x:,.6g}" if math.isfinite(x) else "n/a"


class TimeSeriesMomentum(Strategy):
    name = "tsmom"
    DEFAULTS = {
        "velocity_min": 0.75,
        "adx_min": 20,
        "use_trend_filter": True,
        "er_n": 20,
        # Round-1 research gate (10-family-research.md): path-efficiency floor
        # on the move being ridden (0 = off, the registered ex-ante mask).
        "er_min": 0.0,
    }

    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        p = self.p
        c = fdf["close"]
        v = fdf["rs_mom"]
        fdf["tm_er"] = efficiency_ratio(c, int(p["er_n"]))

        thr = float(p["velocity_min"])
        adx_ok = fdf["adx"] >= float(p["adx_min"])
        if p["use_trend_filter"]:
            trend_l = c > fdf["ema_trend"]
            trend_s = c < fdf["ema_trend"]
        else:
            trend_l = trend_s = pd.Series(True, index=fdf.index)

        long_mask = self._fresh(v >= thr) & adx_ok & trend_l
        short_mask = self._fresh(v <= -thr) & adx_ok & trend_s
        if float(p["er_min"]) > 0.0:
            er_ok = fdf["tm_er"] >= float(p["er_min"])
            long_mask &= er_ok
            short_mask &= er_ok
        return long_mask, short_mask, fdf

    def explain(self, fdf: pd.DataFrame, i: int, direction: str) -> list:
        p = self.p
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        c = float(row["close"])
        v = float(row["rs_mom"])
        thr = float(p["velocity_min"])
        checks: list[GateCheck] = []

        # (1) velocity threshold: risk-adjusted momentum in trade direction.
        fast = (v >= thr) if s == 1 else (v <= -thr)
        checks.append(GateCheck(
            "velocity", "risk-adjusted momentum", bool(fast),
            (f"63-bar risk-adjusted velocity {_fx(v)} is beyond the "
             f"{'+' if s == 1 else '−'}{_fx(thr)} threshold: persistent "
             "directional flow" if fast else
             f"63-bar risk-adjusted velocity {_fx(v)} has not reached the "
             f"{'+' if s == 1 else '−'}{_fx(thr)} threshold: no persistent "
             "flow to ride"),
            value=v if math.isfinite(v) else None, threshold=s * thr))

        # (2) freshness: only the crossing bar may fire.
        if i > 0:
            v_prev = float(fdf["rs_mom"].iloc[i - 1])
            already = (v_prev >= thr) if s == 1 else (v_prev <= -thr)
        else:
            already = False
        checks.append(GateCheck(
            "fresh", "fresh crossing", not already,
            ("velocity crossed the threshold on this bar — the trigger bar"
             if not already else
             "velocity was already beyond the threshold on the prior bar; a "
             "sustained run fires once, and that bar has passed")))

        # (3) ADX regime: momentum needs an established directional regime.
        adx = float(row["adx"])
        adx_min = float(p["adx_min"])
        checks.append(GateCheck(
            "adx", "directional regime (ADX)", bool(adx >= adx_min),
            (f"ADX {_fx(adx)} ≥ {_fx(adx_min)}: an established regime is "
             "carrying the move" if adx >= adx_min else
             f"ADX {_fx(adx)} < {_fx(adx_min)}: velocity without regime is "
             "statistical noise"),
            value=adx if math.isfinite(adx) else None, threshold=adx_min))

        # (4) trend alignment (only when the EMA-200 filter is on).
        if p["use_trend_filter"]:
            ema = float(row["ema_trend"])
            aligned = (c > ema) if s == 1 else (c < ema)
            rel = ">" if s == 1 else "<"
            checks.append(GateCheck(
                "trend", "EMA-200 alignment", bool(aligned),
                (f"close {_fx(c)} {rel} EMA-200 {_fx(ema)}: aligned with the "
                 "primary trend" if aligned else
                 f"close {_fx(c)} is on the wrong side of the EMA-200 "
                 f"{_fx(ema)}: fighting the primary trend"),
                value=c, threshold=ema if math.isfinite(ema) else None))

        # (5) path efficiency (only when the er_min research gate is on).
        er_min = float(p["er_min"])
        if er_min > 0.0:
            er = float(row["tm_er"])
            efficient = er >= er_min
            checks.append(GateCheck(
                "efficiency", "path efficiency", bool(efficient),
                (f"{int(p['er_n'])}-bar efficiency ratio {_fx(er)} ≥ "
                 f"{_fx(er_min)}: the move is a line, not a scribble"
                 if efficient else
                 f"{int(p['er_n'])}-bar efficiency ratio {_fx(er)} < "
                 f"{_fx(er_min)}: choppy path — persistence without "
                 "efficiency mean-reverts"),
                value=er if math.isfinite(er) else None, threshold=er_min))
        return checks

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        atr_v = nz(row["atr"])
        if atr_v <= 0:
            return {"trend": 0.0, "velocity": 0.0, "volume": 0.0,
                    "quality": 0.0, "structure": 0.0}
        return {
            "trend": sig01(s * (nz(row["close"]) - nz(row["ema_trend"])) / (3.0 * atr_v)),
            # signed velocity in the trade direction, saturating ~1.5
            "velocity": clip01(s * nz(row["rs_mom"]) / 1.5),
            "volume": clip01(nz(row["vol_z"]) / 3.0),
            # path efficiency: the move should be a line, not a scribble
            "quality": clip01(nz(row["tm_er"]) / 0.5),
            # room to run: strong but not yet parabolic on the oscillator
            "structure": hump(nz(row["rsi"], 50.0), 60.0 if s == 1 else 40.0, 15.0),
        }
