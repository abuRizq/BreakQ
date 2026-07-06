"""Volatility compression → expansion (Family B of the portfolio campaign).

Pre-registered hypothesis (docs/portfolio-campaign/00-preregistration.md):
when realized volatility compresses far below its recent norm — Bollinger
bands fully inside the Keltner channel, the canonical squeeze — the
subsequent expansion is directional and tradable at the release bar.

Long: the setup is ARMED when the squeeze held for at least
``min_squeeze_bars`` on any of the prior ``arm_grace_bars`` bars; it FIRES on
the first close above the prior ``release_lookback``-bar Donchian high
(channel shifted one bar so the release bar cannot define its own level).
Short is the mirror image. Strictly causal: bar *i* uses bars <= *i* only.

Round-1 research gates (docs/portfolio-campaign/10-family-research.md, all
opt-in — defaults leave the registered mask byte-for-byte unchanged):
``vol_z_min`` (release-bar participation floor, ≤0 = off), ``max_ratio``
(pre-release squeeze-depth ceiling on the rolling-min BB/KC width ratio over
the arm window — deeper compression stores more energy; ≥99 = off), and
``use_trend_filter`` (EMA-200 alignment of the resolution, default off).
"""
from __future__ import annotations

import math

import pandas as pd

from breakq.domain.indicators import bollinger, donchian, keltner, streak_true
from breakq.domain.narration.diagnostics import GateCheck
from .base import Strategy, clip01, hump, nz, sig01


def _fx(x) -> str:
    """NaN-safe number formatting for gate narration."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "n/a"
    return f"{x:,.6g}" if math.isfinite(x) else "n/a"


class CompressionExpansion(Strategy):
    name = "compression"
    DEFAULTS = {
        "bb_n": 20,
        "bb_k": 2.0,
        "kc_n": 20,
        "kc_mult": 1.5,
        # the squeeze must have persisted this long to store energy ...
        "min_squeeze_bars": 3,
        # ... on at least one of this many bars before the release bar
        "arm_grace_bars": 3,
        "release_lookback": 10,
        # Round-1 research gates (all off by default):
        "vol_z_min": 0.0,        # release-bar participation floor (<=0 = off)
        "max_ratio": 99.0,       # pre-release depth ceiling (>=99 = off)
        "use_trend_filter": False,
    }

    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        p = self.p
        c, h, l = fdf["close"], fdf["high"], fdf["low"]

        bb = bollinger(c, int(p["bb_n"]), float(p["bb_k"]))
        kc = keltner(h, l, c, int(p["kc_n"]), float(p["kc_mult"]))
        squeeze_on = (bb["upper"] < kc["upper"]) & (bb["lower"] > kc["lower"])
        streak = streak_true(squeeze_on)
        # armed at i <=> some bar in [i-grace, i-1] carried a streak >= min
        armed = (streak.shift(1)
                 .rolling(int(p["arm_grace_bars"]))
                 .max() >= int(p["min_squeeze_bars"]))

        dc = donchian(h, l, int(p["release_lookback"]))
        hi = dc["upper"].shift(1)
        lo = dc["lower"].shift(1)

        kc_w = kc["upper"] - kc["lower"]
        fdf["cx_hi"] = hi
        fdf["cx_lo"] = lo
        fdf["cx_streak"] = streak
        fdf["cx_ratio"] = (bb["upper"] - bb["lower"]) / kc_w.where(kc_w > 0)
        # depth of the compression that armed this setup: the tightest BB/KC
        # ratio over the same shifted window the armed streak looks at
        fdf["cx_depth"] = (fdf["cx_ratio"].shift(1)
                           .rolling(int(p["arm_grace_bars"])).min())

        long_mask = self._fresh(c > hi) & armed
        short_mask = self._fresh(c < lo) & armed
        if float(p["vol_z_min"]) > 0.0:
            vol_ok = fdf["vol_z"] >= float(p["vol_z_min"])
            long_mask &= vol_ok
            short_mask &= vol_ok
        if float(p["max_ratio"]) < 99.0:
            deep_ok = fdf["cx_depth"] <= float(p["max_ratio"])
            long_mask &= deep_ok
            short_mask &= deep_ok
        if p["use_trend_filter"]:
            long_mask &= c > fdf["ema_trend"]
            short_mask &= c < fdf["ema_trend"]
        return long_mask, short_mask, fdf

    def _armed_at(self, fdf: pd.DataFrame, i: int) -> tuple[bool, float]:
        """Scalar re-evaluation of the armed gate at bar *i* (matches the
        shifted rolling max exactly, incl. the NaN warm-up -> False)."""
        grace = int(self.p["arm_grace_bars"])
        if i < grace:
            return False, float("nan")
        best = float(fdf["cx_streak"].iloc[i - grace:i].max())
        return best >= int(self.p["min_squeeze_bars"]), best

    def explain(self, fdf: pd.DataFrame, i: int, direction: str) -> list:
        p = self.p
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        c = float(row["close"])
        level = float(row["cx_hi"]) if s == 1 else float(row["cx_lo"])
        side = "high" if s == 1 else "low"
        lb = int(p["release_lookback"])
        checks: list[GateCheck] = []

        # (1) release break: first close beyond the prior N-bar extreme.
        broke = (c > level) if s == 1 else (c < level)
        checks.append(GateCheck(
            "release_break", f"{lb}-bar release break", bool(broke),
            (f"close {_fx(c)} cleared the prior {lb}-bar {side} {_fx(level)}: "
             "the compression is resolving this way" if broke else
             f"close {_fx(c)} has not cleared the prior {lb}-bar {side} "
             f"{_fx(level)}: no directional resolution yet"),
            value=c, threshold=level if math.isfinite(level) else None))

        # (2) freshness: only the FIRST bar of the resolution may fire.
        if i > 0:
            prev = fdf.iloc[i - 1]
            lvl_prev = float(prev["cx_hi"]) if s == 1 else float(prev["cx_lo"])
            c_prev = float(prev["close"])
            already = (c_prev > lvl_prev) if s == 1 else (c_prev < lvl_prev)
        else:
            already = False
        checks.append(GateCheck(
            "fresh", "fresh trigger", not already,
            ("this is the first bar of the resolution — the trigger bar"
             if not already else
             "the release level was already cleared on the prior bar; an "
             "expansion fires once, and that bar has passed")))

        # (3) armed: a mature squeeze on one of the prior grace bars.
        armed, best = self._armed_at(fdf, i)
        min_bars = int(p["min_squeeze_bars"])
        grace = int(p["arm_grace_bars"])
        checks.append(GateCheck(
            "armed", "mature squeeze", bool(armed),
            (f"squeeze streak reached {_fx(best)} bars within the last {grace} "
             f"bars (≥ {min_bars}): compressed energy is stored" if armed else
             f"no squeeze streak ≥ {min_bars} bars within the last {grace} "
             f"bars (best {_fx(best)}): nothing is compressed, a break here "
             "is ordinary churn"),
            value=best if math.isfinite(best) else None, threshold=float(min_bars)))

        # (4) release-bar participation (only when the research gate is on).
        vz_min = float(p["vol_z_min"])
        if vz_min > 0.0:
            vol_z = float(row["vol_z"])
            ok = vol_z >= vz_min
            checks.append(GateCheck(
                "volume", "release participation", bool(ok),
                (f"volume z-score {_fx(vol_z)} ≥ {_fx(vz_min)}: real "
                 "participation behind the expansion" if ok else
                 f"volume z-score {_fx(vol_z)} < {_fx(vz_min)}: the release "
                 "lacks participation"),
                value=vol_z if math.isfinite(vol_z) else None, threshold=vz_min))

        # (5) squeeze depth (only when the research gate is on).
        max_ratio = float(p["max_ratio"])
        if max_ratio < 99.0:
            depth = float(row["cx_depth"])
            ok = depth <= max_ratio
            checks.append(GateCheck(
                "depth", "compression depth", bool(ok),
                (f"tightest pre-release BB/KC ratio {_fx(depth)} ≤ "
                 f"{_fx(max_ratio)}: a deep squeeze with stored energy" if ok
                 else
                 f"tightest pre-release BB/KC ratio {_fx(depth)} > "
                 f"{_fx(max_ratio)}: a shallow squeeze — not the researched "
                 "setup"),
                value=depth if math.isfinite(depth) else None,
                threshold=max_ratio))

        # (6) trend alignment (only when the EMA-200 filter is on).
        if p["use_trend_filter"]:
            ema = float(row["ema_trend"])
            aligned = (c > ema) if s == 1 else (c < ema)
            rel = ">" if s == 1 else "<"
            checks.append(GateCheck(
                "trend", "EMA-200 alignment", bool(aligned),
                (f"close {_fx(c)} {rel} EMA-200 {_fx(ema)}: the compression "
                 "resolves with the primary trend" if aligned else
                 f"close {_fx(c)} is on the wrong side of the EMA-200 "
                 f"{_fx(ema)}: a counter-trend resolution"),
                value=c, threshold=ema if math.isfinite(ema) else None))
        return checks

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        row = fdf.iloc[i]
        s = 1 if direction == "long" else -1
        atr_v = nz(row["atr"])
        if atr_v <= 0:
            return {"trend": 0.0, "velocity": 0.0, "volume": 0.0,
                    "quality": 0.0, "structure": 0.0}
        level = nz(row["cx_hi"]) if s == 1 else nz(row["cx_lo"])
        ext = s * (nz(row["close"]) - level) / atr_v
        # compression depth just before the release (BB width / KC width < 1
        # inside a squeeze; deeper = more stored energy)
        ratio_prev = nz(fdf["cx_ratio"].iloc[i - 1], 1.2) if i > 0 else 1.2
        return {
            "trend": sig01(s * (nz(row["close"]) - nz(row["ema_trend"])) / (3.0 * atr_v)),
            "velocity": clip01((nz(row["adx"]) - 15.0) / 30.0),
            "volume": clip01(nz(row["vol_z"]) / 3.0),
            # decisive but not over-extended release close (~0.5 ATR beyond)
            "quality": hump(ext, 0.5, 0.45),
            "structure": clip01((1.2 - ratio_prev) / 0.8),
        }
