"""Market Regime Classifier (MRC).

A standalone, strictly-causal detector of the market state in which trend
*continuation* (momentum) has positive expectancy. Continuation pays in clean,
not-yet-exhausted directional trends and bleeds in chop and in late, parabolic
moves. The classifier captures exactly that with three orthogonal, economically
motivated measures, all computed from bars <= i only:

  * Kaufman **efficiency ratio** (`er`) -- net move / path length. High = a
    straight, efficient trend; low = directionless chop. Gate: er >= ``er_min``
    (avoid chop) and er <= ``er_max`` (optional: avoid blow-off parabolas).
  * **Choppiness index** (`ci`) in [0, 100] -- high = ranging, low = trending.
    Gate: ci <= ``ci_max``.
  * **ADX** band -- trend strength, but capped: an already-extended trend
    (high ADX) is near exhaustion and mean-reverts. Gate: ``adx_min`` <= adx
    <= ``adx_max``.

``trend_regime(fdf)`` returns a boolean Series (True = momentum-favourable).
Empirically (scripts/regime_research.py, scripts/regime_gate_scan.py) the band
er>=0.20 / ci<=45 / adx<=30 separates winning momentum trades from losing ones
*consistently across both the 2023-2025 and 2025-2026 regimes* -- i.e. the
regime is causally detectable, not hindsight. Defaults below are no-ops so the
classifier is inert until explicitly configured (preserves legacy behaviour and
the no-lookahead tests).
"""
from __future__ import annotations

import pandas as pd

from ..indicators import choppiness_index, efficiency_ratio


class RegimeClassifier:
    DEFAULTS = {
        "er_bars": 20,
        "er_min": 0.0,       # 0 = off (admit any efficiency)
        "er_max": 1.01,      # >1 = off (er is bounded by 1; no parabola cap)
        "ci_bars": 14,
        "ci_max": 1000.0,    # large = off (admit any choppiness)
        "adx_min": 0.0,      # 0 = off
        "adx_max": 1000.0,   # large = off (no exhaustion cap)
    }

    def __init__(self, params: dict | None = None):
        merged = {**self.DEFAULTS, **(params or {})}
        unknown = set(merged) - set(self.DEFAULTS)
        if unknown:
            raise ValueError(f"regime: unknown params {sorted(unknown)}")
        self.p = merged

    def efficiency(self, fdf: pd.DataFrame) -> pd.Series:
        return efficiency_ratio(fdf["close"], int(self.p["er_bars"]))

    def choppiness(self, fdf: pd.DataFrame) -> pd.Series:
        return choppiness_index(fdf["high"], fdf["low"], fdf["close"], int(self.p["ci_bars"]))

    def trend_regime(self, fdf: pd.DataFrame) -> pd.Series:
        """Boolean Series: True where the symbol is in a clean, non-exhausted
        directional trend (momentum-favourable). NaN feature bars are False."""
        p = self.p
        er = self.efficiency(fdf)
        ci = self.choppiness(fdf)
        adx = fdf["adx"]
        mask = (
            (er >= float(p["er_min"])) & (er <= float(p["er_max"]))
            & (ci <= float(p["ci_max"]))
            & (adx >= float(p["adx_min"])) & (adx <= float(p["adx_max"]))
        )
        return mask.fillna(False)

    def score(self, fdf: pd.DataFrame) -> pd.Series:
        """Continuous [0, 1] 'trendiness' for diagnostics / soft weighting:
        the mean of efficiency and inverted, normalized choppiness."""
        er = self.efficiency(fdf).clip(0.0, 1.0)
        ci = (1.0 - self.choppiness(fdf) / 100.0).clip(0.0, 1.0)
        return ((er + ci) / 2.0).fillna(0.0)
