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
from .regime import RegimeClassifier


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
        # Continuation works on MODERATE, not exhausted, trends. Ledger study:
        # entries with a wide EMA-stack spread (already extended) or an
        # exhausted ADX are net losers. Cap both (large value = off, which
        # preserves legacy behaviour and the no-lookahead tests).
        "max_stack_atr": 99.0,   # reject if directional (ef-es)/ATR exceeds this
        "max_adx": 99.0,         # reject if ADX exceeds this (trend exhaustion)
        # macro-trend regime gate: require the EMA-200 to be sloping in the
        # trade direction over this many bars (continuation should not fight the
        # macro trend). 0 = off (preserves legacy behaviour and tests).
        "trend_slope_bars": 0,
        # Market Regime Classifier gate (see signals/regime.py). When enabled,
        # only fire in a clean, non-exhausted trend regime -- the state where
        # continuation has positive expectancy in BOTH historical regimes. The
        # sub-params below are forwarded to RegimeClassifier; defaults are
        # no-ops so the gate is inert until `regime_gate: true` is set.
        "regime_gate": False,
        "regime_er_bars": 20,
        "regime_er_min": 0.0,
        "regime_er_max": 1.01,
        "regime_ci_bars": 14,
        "regime_ci_max": 1000.0,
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
        sb = int(p["trend_slope_bars"])
        if sb > 0:
            # causal: ema_trend at bar i vs bar i-sb (no future info)
            rising = fdf["ema_trend"] > fdf["ema_trend"].shift(sb)
            regime_l = regime_l & rising
            regime_s = regime_s & ~rising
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
        adx_v = fdf["adx"]
        adx_ok = (adx_v >= float(p["adx_min"])) & (adx_v <= float(p["max_adx"]))
        # directional EMA-stack spread in ATRs; cap it so we skip late, extended
        # entries (anti-predictive in the ledger). Causal: ef/em/es and atr are
        # all computed from closes up to bar i.
        spread = (ef - es) / atr_s.where(atr_s > 0)
        cap = float(p["max_stack_atr"])
        stack_l = stack_l & (spread <= cap)
        stack_s = stack_s & (-spread <= cap)

        # Market Regime Classifier gate: only trade continuation in a clean,
        # non-exhausted trend regime. Causal (efficiency/choppiness use bars<=i).
        if p["regime_gate"]:
            regime = RegimeClassifier({
                "er_bars": int(p["regime_er_bars"]),
                "er_min": float(p["regime_er_min"]),
                "er_max": float(p["regime_er_max"]),
                "ci_bars": int(p["regime_ci_bars"]),
                "ci_max": float(p["regime_ci_max"]),
                "adx_min": float(p["adx_min"]),
                "adx_max": float(p["max_adx"]),
            })
            regime_ok = regime.trend_regime(fdf)
            fdf["mo_regime_er"] = regime.efficiency(fdf)
            fdf["mo_regime_ci"] = regime.choppiness(fdf)
            stack_l = stack_l & regime_ok
            stack_s = stack_s & regime_ok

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
