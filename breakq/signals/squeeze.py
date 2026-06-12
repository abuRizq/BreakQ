"""Volatility squeeze breakout (TTM-squeeze style).

Squeeze ON: Bollinger Bands fully inside Keltner Channels (volatility
compression). Fire on the first bar the squeeze releases after a minimum
duration, in the direction of the momentum oscillator (rolling linear
regression of price minus a Donchian/SMA midline), requiring the momentum
to be expanding.
"""
from __future__ import annotations

import pandas as pd

from ..indicators import bollinger, donchian, keltner, linreg_endpoint, sma, streak_true
from .base import Strategy, clip01, nz, sig01


class SqueezeBreakout(Strategy):
    name = "squeeze"
    DEFAULTS = {
        "bb_n": 20,
        "bb_k": 2.0,
        "kc_n": 20,
        "kc_mult": 1.5,
        "mom_n": 20,
        "min_squeeze_bars": 6,
        "use_trend_filter": False,
    }

    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        p = self.p
        h, l, c = fdf["high"], fdf["low"], fdf["close"]
        bb = bollinger(c, int(p["bb_n"]), float(p["bb_k"]))
        kc = keltner(h, l, c, int(p["kc_n"]), float(p["kc_mult"]))

        on = (bb["upper"] < kc["upper"]) & (bb["lower"] > kc["lower"])
        dur = streak_true(on)
        bw = bb["upper"] - bb["lower"]
        fdf["sq_on"] = on
        fdf["sq_dur"] = dur
        fdf["sq_ratio"] = (kc["upper"] - kc["lower"]) / bw.where(bw > 0)

        mom_n = int(p["mom_n"])
        basis = (donchian(h, l, mom_n)["mid"] + sma(c, mom_n)) / 2.0
        mom = linreg_endpoint(c - basis, mom_n)
        fdf["sq_mom"] = mom

        released = (
            on.shift(1, fill_value=False)
            & ~on
            & (dur.shift(1).fillna(0) >= int(p["min_squeeze_bars"]))
        )
        long_mask = released & (mom > 0) & (mom > mom.shift(1))
        short_mask = released & (mom < 0) & (mom < mom.shift(1))

        if p["use_trend_filter"]:
            long_mask = long_mask & (c > fdf["ema_trend"])
            short_mask = short_mask & (c < fdf["ema_trend"])
        return long_mask, short_mask, fdf

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        row = fdf.iloc[i]
        prev = fdf.iloc[i - 1] if i > 0 else row
        s = 1 if direction == "long" else -1
        atr_v = nz(row["atr"])
        if atr_v <= 0:
            return {"trend": 0.0, "momentum": 0.0, "volume": 0.0, "quality": 0.0, "structure": 0.0}
        return {
            "trend": sig01(s * (nz(row["close"]) - nz(row["ema_trend"])) / (3.0 * atr_v)),
            "momentum": clip01(abs(nz(row["sq_mom"])) / (1.5 * atr_v)),
            "volume": clip01(nz(row["vol_z"]) / 3.0),
            # longer compression stores more energy
            "quality": clip01(nz(prev["sq_dur"]) / 20.0),
            # how deep inside the Keltner channel the Bollinger bands were
            "structure": clip01(nz(prev["sq_ratio"], 1.0) - 1.0),
        }
