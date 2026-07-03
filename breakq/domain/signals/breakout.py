"""Donchian channel breakout with volume, trend-filter and ADX filters.

Long: first close above the prior N-bar high (channel shifted by one bar so
the current bar cannot define its own breakout level), confirmed by a volume
z-score surge and either an established ADX or a rising one, optionally
gated by the EMA-200 trend filter. Short is the mirror image.
"""
from __future__ import annotations

import math

import pandas as pd

from breakq.domain.indicators import donchian
from breakq.domain.narration.diagnostics import GateCheck
from .base import Strategy, clip01, hump, nz, sig01


def _fx(x) -> str:
    """NaN-safe price formatting for gate narration."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "n/a"
    return f"{x:,.6g}" if math.isfinite(x) else "n/a"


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

    def explain(self, fdf: pd.DataFrame, i: int, direction: str) -> list:
        """Scalar re-evaluation of every compute() gate at bar *i*, with the
        observed numbers, for the narration layer.  Comparison semantics match
        the vectorized masks exactly (NaN comparisons are False), so
        ``all(c.passed) == mask.iloc[i]`` — covered by tests."""
        p = self.p
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        c = float(row["close"])
        level = float(row["bo_hi"]) if s == 1 else float(row["bo_lo"])
        side = "high" if s == 1 else "low"
        lb = int(p["lookback"])
        checks: list[GateCheck] = []

        # (1) channel break: first close beyond the prior N-bar extreme.
        broke = (c > level) if s == 1 else (c < level)
        gap = s * (c - level)
        gap_pct = gap / level if math.isfinite(level) and level > 0 else float("nan")
        checks.append(GateCheck(
            "channel_break", f"{lb}-bar channel break", bool(broke),
            (f"close {_fx(c)} cleared the prior {lb}-bar {side} {_fx(level)} "
             f"by {_fx(gap)} ({_fx(gap_pct * 100)}%)" if broke else
             f"close {_fx(c)} has not cleared the prior {lb}-bar {side} "
             f"{_fx(level)} — {_fx(-gap)} ({_fx(-gap_pct * 100)}%) shy of the "
             "trigger"),
            value=c, threshold=level if math.isfinite(level) else None))

        # (2) freshness: only the FIRST bar of a sustained break may fire.
        if i > 0:
            prev = fdf.iloc[i - 1]
            lvl_prev = float(prev["bo_hi"]) if s == 1 else float(prev["bo_lo"])
            c_prev = float(prev["close"])
            already = (c_prev > lvl_prev) if s == 1 else (c_prev < lvl_prev)
        else:
            already = False
        checks.append(GateCheck(
            "fresh", "fresh trigger", not already,
            ("this is the first bar beyond the channel — the trigger bar"
             if not already else
             "the channel was already broken on the prior bar; a sustained "
             "run fires once, and that bar has passed")))

        # (3) ADX: established trend energy, or building within 5 pts and rising.
        adx = float(row["adx"])
        adx_min = float(p["adx_min"])
        d3 = (adx - float(fdf["adx"].iloc[i - 3])) if i >= 3 else float("nan")
        established = adx >= adx_min
        building = (adx >= adx_min - 5) and (d3 > 0)
        checks.append(GateCheck(
            "adx", "trend energy (ADX)", bool(established or building),
            (f"ADX {_fx(adx)} ≥ {_fx(adx_min)}: established directional energy"
             if established else
             f"ADX {_fx(adx)} within 5 of the {_fx(adx_min)} floor and rising "
             f"(Δ3 = +{_fx(d3)}): building trend accepted" if building else
             f"ADX {_fx(adx)} < {_fx(adx_min)} and not rising (Δ3 = {_fx(d3)}): "
             "no directional energy behind a break"),
            value=adx, threshold=adx_min))

        # (4) volume surge: participation must confirm the move.
        vol_z = float(row["vol_z"])
        vz_min = float(p["vol_z_min"])
        checks.append(GateCheck(
            "volume", "volume surge", bool(vol_z >= vz_min),
            (f"volume z-score {_fx(vol_z)} ≥ {_fx(vz_min)}: genuine "
             "participation behind the move" if vol_z >= vz_min else
             f"volume z-score {_fx(vol_z)} < {_fx(vz_min)}: no participation "
             "surge — a breakout without volume is suspect"),
            value=vol_z, threshold=vz_min))

        # (5) base tightness: the pre-break channel width in ATRs.
        atr_v = float(row["atr"])
        width = ((float(row["bo_hi"]) - float(row["bo_lo"])) / atr_v
                 if atr_v > 0 else float("nan"))
        max_w = float(p["max_width_atr"])
        checks.append(GateCheck(
            "width", "base tightness", bool(width <= max_w),
            (f"channel width {_fx(width)} ATR ≤ {_fx(max_w)}: a tight base "
             "with stored energy" if width <= max_w else
             f"channel width {_fx(width)} ATR > {_fx(max_w)}: the base is too "
             "loose — wide channels break sloppily"
             if math.isfinite(width) else
             "channel width unavailable (ATR not positive at this bar)"),
            value=width if math.isfinite(width) else None, threshold=max_w))

        # (6) trend alignment (only when the EMA-200 filter is on).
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
        return checks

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
