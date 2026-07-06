"""Session/calendar opening-range breakout (Family E).

Pre-registered hypothesis (docs/portfolio-campaign/00-preregistration.md):
venue session boundaries impose repeatable liquidity/flow structure — the
break of the opening range continues. Two modes share one mechanism:
``session: "day"`` anchors the range on each calendar day (session-structured
assets), ``session: "week"`` anchors it on each ISO week (24/7 crypto, where
the week boundary is the only real session seam).

The range is the high/low of the first ``range_bars`` bars of the session;
from the next bar on, the first close beyond the range (with a mild volume
confirmation) fires in that direction. Sessions/days are read from the bar
stamps (the provider's clock), so the logic stays strictly causal: bar *i*
uses bars <= *i* only. If the data window opens mid-session, only that first
partial session's range is affected — a window artifact, not a leak.

Registered deviation (see the pre-registration document): the ex-ante spec's
session-close time-stop is not expressible in the engine's exit vocabulary
(stop / targets / trail); the fixed 2R target + tight stop bound the holding
period instead, and the Swing account type makes overnight holds legal.
"""
from __future__ import annotations

import math

import pandas as pd

from breakq.domain.narration.diagnostics import GateCheck
from .base import Strategy, clip01, hump, nz, sig01


def _fx(x) -> str:
    """NaN-safe number formatting for gate narration."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "n/a"
    return f"{x:,.6g}" if math.isfinite(x) else "n/a"


class SessionORB(Strategy):
    name = "session_orb"
    DEFAULTS = {
        "session": "week",       # "week" (24/7 assets) or "day" (session assets)
        "range_bars": 2,
        "vol_z_min": 0.5,
    }

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        if self.p["session"] not in ("week", "day"):
            raise ValueError(
                f"{self.name}: session must be 'week' or 'day', "
                f"got {self.p['session']!r}")

    def _labels(self, idx: pd.DatetimeIndex):
        if self.p["session"] == "week":
            iso = pd.Series(idx, index=idx).dt.isocalendar()
            return (iso["year"].astype("int64") * 100
                    + iso["week"].astype("int64")).to_numpy()
        return idx.normalize().to_numpy()

    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        p = self.p
        c = fdf["close"]
        labels = self._labels(fdf.index)
        pos = fdf.groupby(labels).cumcount()
        rb = int(p["range_bars"])

        in_window = pos < rb
        # cummax/cummin leave NaN at the masked (post-window) positions, so
        # forward-fill WITHIN each session to carry the range level forward
        rng_hi = (fdf["high"].where(in_window)
                  .groupby(labels).cummax().groupby(labels).ffill())
        rng_lo = (fdf["low"].where(in_window)
                  .groupby(labels).cummin().groupby(labels).ffill())
        eligible = pos >= rb
        hi = rng_hi.where(eligible)
        lo = rng_lo.where(eligible)

        fdf["so_hi"] = hi
        fdf["so_lo"] = lo

        vol_ok = fdf["vol_z"] >= float(p["vol_z_min"])
        long_mask = self._fresh(c > hi) & vol_ok
        short_mask = self._fresh(c < lo) & vol_ok
        return long_mask, short_mask, fdf

    def explain(self, fdf: pd.DataFrame, i: int, direction: str) -> list:
        p = self.p
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        c = float(row["close"])
        level = float(row["so_hi"]) if s == 1 else float(row["so_lo"])
        side = "high" if s == 1 else "low"
        unit = "week" if p["session"] == "week" else "session"
        rb = int(p["range_bars"])
        checks: list[GateCheck] = []

        # (1) the opening range must exist (first range_bars bars have passed).
        formed = math.isfinite(level)
        checks.append(GateCheck(
            "range_formed", "opening range formed", bool(formed),
            (f"the {unit}'s first-{rb}-bar range is set "
             f"({side} {_fx(level)}): the market has voted" if formed else
             f"the {unit}'s opening range is still forming (needs {rb} bars): "
             "no reference structure yet")))

        # (2) the break of the opening range.
        broke = (c > level) if s == 1 else (c < level)
        checks.append(GateCheck(
            "orb_break", "opening-range break", bool(broke),
            (f"close {_fx(c)} cleared the {unit}-open range {side} "
             f"{_fx(level)}: initiative flow beyond the open auction"
             if broke else
             f"close {_fx(c)} has not cleared the {unit}-open range {side} "
             f"{_fx(level)}: price still inside the opening auction"),
            value=c, threshold=level if formed else None))

        # (3) freshness: only the first bar beyond the range may fire.
        if i > 0:
            prev = fdf.iloc[i - 1]
            lvl_prev = float(prev["so_hi"]) if s == 1 else float(prev["so_lo"])
            c_prev = float(prev["close"])
            already = (c_prev > lvl_prev) if s == 1 else (c_prev < lvl_prev)
        else:
            already = False
        checks.append(GateCheck(
            "fresh", "fresh trigger", not already,
            ("first bar beyond the range — the trigger bar" if not already else
             "the range was already broken on the prior bar; a break fires "
             "once, and that bar has passed")))

        # (4) participation: a mild volume confirmation.
        vol_z = float(row["vol_z"])
        vz_min = float(p["vol_z_min"])
        checks.append(GateCheck(
            "volume", "participation", bool(vol_z >= vz_min),
            (f"volume z-score {_fx(vol_z)} ≥ {_fx(vz_min)}: real participation "
             "behind the range break" if vol_z >= vz_min else
             f"volume z-score {_fx(vol_z)} < {_fx(vz_min)}: the break lacks "
             "participation"),
            value=vol_z if math.isfinite(vol_z) else None, threshold=vz_min))
        return checks

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        atr_v = nz(row["atr"])
        if atr_v <= 0:
            return {"trend": 0.0, "velocity": 0.0, "volume": 0.0,
                    "quality": 0.0, "structure": 0.0}
        level = nz(row["so_hi"]) if s == 1 else nz(row["so_lo"])
        ext = s * (nz(row["close"]) - level) / atr_v
        width = (nz(row["so_hi"]) - nz(row["so_lo"])) / atr_v
        return {
            "trend": sig01(s * (nz(row["close"]) - nz(row["ema_trend"])) / (3.0 * atr_v)),
            "velocity": clip01((nz(row["adx"]) - 15.0) / 30.0),
            "volume": clip01(nz(row["vol_z"]) / 3.0),
            # a decisive but not over-extended break of the opening range
            "quality": hump(ext, 0.5, 0.45),
            # a tight opening auction (in ATRs) breaks more cleanly
            "structure": clip01((4.0 - width) / 3.0),
        }
