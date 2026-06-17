"""Temporal-window arithmetic shared by the three WFO-CV engines.

Everything here is pure, side-effect-free geometry over a real calendar timeline
``[t_min, t_max]`` (UTC timestamps) — month-denominated walk-forward windows, an
equal-time block partition for CPCV, and the purge/embargo gaps that keep
adjacent blocks information-isolated.  No backtests run here; the engines call
``WFOCVHarness.evaluate`` with the boundaries these helpers produce.

The bar↔month conversion is calendar-aware (crypto trades 24/7; equities ~252
sessions) so a "24-month" window means the same thing on 4h crypto as on daily
equities.  When the available history is shorter than the requested window the
caller (each engine) adapts — these helpers simply report what fits.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from breakq.shared.timeframes import bars_per_year

# Average calendar days per month (Gregorian) — used only for span estimates.
_DAYS_PER_MONTH = 365.25 / 12.0


def bars_per_month(timeframe: str, calendar: str = "crypto") -> float:
    """Expected number of bars in one calendar month for *timeframe*."""
    return bars_per_year(timeframe, _norm_calendar(calendar)) / 12.0


def _norm_calendar(calendar: str) -> str:
    """Map provider calendar tags onto the two ``bars_per_year`` regimes."""
    return "equities" if str(calendar).lower() in ("equities", "nyse") else "crypto"


def span_months(t_min: pd.Timestamp, t_max: pd.Timestamp) -> float:
    """Calendar months between two timestamps (fractional)."""
    return (t_max - t_min).total_seconds() / (_DAYS_PER_MONTH * 86400.0)


@dataclass
class WFWindow:
    """One walk-forward fold: a train (IS) span immediately followed by an OOS span."""

    index: int
    train_start: pd.Timestamp
    train_end: pd.Timestamp        # == test_start (no gap; OOS is strictly after train)
    test_start: pd.Timestamp
    test_end: pd.Timestamp

    def as_dict(self) -> dict:
        return {
            "fold": self.index,
            "train": [str(self.train_start), str(self.train_end)],
            "test": [str(self.test_start), str(self.test_end)],
        }


def walk_forward_windows(
    t_min: pd.Timestamp,
    t_max: pd.Timestamp,
    train_months: float,
    test_months: float,
    step_months: float,
    scheme: str = "rolling",
) -> list[WFWindow]:
    """Generate overlapping train→OOS folds across ``[t_min, t_max]``.

    rolling   train is a fixed ``train_months`` window that rolls forward by
              ``step_months`` (consecutive trains overlap by train-step months).
    anchored  train always starts at ``t_min`` and expands (production WFA).

    OOS is the ``test_months`` immediately following each train window, and the
    timeline advances by ``step_months`` per fold — so successive OOS windows are
    sequential and non-overlapping when ``step_months == test_months`` (the
    canonical 24/6/6 setup).
    """
    train = pd.DateOffset(months=_round_months(train_months))
    test = pd.DateOffset(months=_round_months(test_months))
    step = pd.DateOffset(months=_round_months(max(0.5, step_months)))

    windows: list[WFWindow] = []
    i = 0
    test_start = t_min + train
    while True:
        test_end = test_start + test
        if test_start >= t_max:
            break
        # clamp the final OOS window to the available history
        test_end = min(test_end, t_max)
        train_start = t_min if scheme == "anchored" else max(t_min, test_start - train)
        # require a non-degenerate OOS span
        if (test_end - test_start).total_seconds() <= 0:
            break
        windows.append(WFWindow(i, train_start, test_start, test_start, test_end))
        i += 1
        test_start = test_start + step
    return windows


def equal_time_blocks(t_min: pd.Timestamp, t_max: pd.Timestamp, n: int) -> list:
    """Partition ``[t_min, t_max]`` into ``n`` contiguous equal-duration blocks.

    Returns ``[(start, end), ...]`` half-open in spirit (the engines slice
    ``df.loc[start:end]`` inclusively, then trim the trailing embargo).
    """
    n = max(1, int(n))
    total = (t_max - t_min) / n
    bounds = [t_min + total * k for k in range(n + 1)]
    bounds[-1] = t_max
    return [(bounds[k], bounds[k + 1]) for k in range(n)]


def embargo_end(start: pd.Timestamp, end: pd.Timestamp, embargo_frac: float,
                purge_bars: int, timeframe: str) -> pd.Timestamp:
    """Trailing boundary of a block AFTER applying the embargo gap.

    The embargo removes the last ``max(embargo_frac·span, purge_bars)`` bars of a
    block so a position opened near the seam cannot leak its outcome into the
    block that follows it (López de Prado purge/embargo, adapted to fixed-param
    block backtests).  The warmup at each block's *leading* edge serves as the
    complementary purge.
    """
    from breakq.shared.timeframes import tf_seconds

    span_s = (end - start).total_seconds()
    bar_s = tf_seconds(timeframe)
    block_bars = span_s / bar_s if bar_s > 0 else 0.0
    emb_bars = max(float(purge_bars), embargo_frac * block_bars)
    cut = pd.Timedelta(seconds=emb_bars * bar_s)
    new_end = end - cut
    return new_end if new_end > start else end


def _round_months(m: float) -> int:
    """Whole-month offset (``DateOffset`` needs an int); never below 1."""
    return max(1, int(round(float(m))))
