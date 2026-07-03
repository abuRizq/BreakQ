"""Timeframe utilities shared across the engine."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

TF_SECONDS: dict[str, int] = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "8h": 28800,
    "12h": 43200,
    "1d": 86400,
    "3d": 259200,
    "1w": 604800,
}

PANDAS_FREQ: dict[str, str] = {
    "1m": "1min",
    "3m": "3min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "2h": "2h",
    "4h": "4h",
    "6h": "6h",
    "8h": "8h",
    "12h": "12h",
    "1d": "1D",
    "3d": "3D",
    "1w": "7D",
}


def tf_seconds(timeframe: str) -> int:
    try:
        return TF_SECONDS[timeframe]
    except KeyError:
        raise ValueError(
            f"unsupported timeframe {timeframe!r}; supported: {', '.join(TF_SECONDS)}"
        ) from None


def pandas_freq(timeframe: str) -> str:
    tf_seconds(timeframe)  # validate
    return PANDAS_FREQ[timeframe]


# ── the bar clock ─────────────────────────────────────────────────────────────
# Venues stamp a bar by its OPEN and align bar boundaries to fixed multiples of
# the timeframe from the UTC epoch (Binance klines; MT5 does the same in the
# broker *server's* clock — callers shift by the provider's clock offset).  The
# weekly frame is the one exception: exchange weekly candles open on Monday
# 00:00, and the epoch (1970-01-01) was a Thursday, so weeks are anchored to the
# first Monday after the epoch (1970-01-05).
_WEEK_ANCHOR_S = 4 * 86400


def floor_bar_open(ts: datetime, timeframe: str) -> datetime:
    """UTC open of the bar that contains *ts* (aware datetimes only)."""
    step = tf_seconds(timeframe)
    anchor = _WEEK_ANCHOR_S if timeframe == "1w" else 0
    epoch_s = ts.timestamp()
    open_s = (epoch_s - anchor) // step * step + anchor
    return datetime.fromtimestamp(open_s, tz=timezone.utc)


def latest_closed_bar_open(ts: datetime, timeframe: str) -> datetime:
    """Open of the newest bar that has fully CLOSED as of *ts* — i.e. the bar a
    live scan is expected to evaluate.  The bar containing *ts* is still forming
    (a bar closing exactly at *ts* counts as closed)."""
    return floor_bar_open(ts, timeframe) - timedelta(seconds=tf_seconds(timeframe))


def next_bar_close(ts: datetime, timeframe: str) -> datetime:
    """The first bar-close boundary strictly AFTER *ts* — when the bar currently
    forming at *ts* will close (a *ts* exactly on a boundary returns the next
    one; that bar just closed)."""
    return floor_bar_open(ts, timeframe) + timedelta(seconds=tf_seconds(timeframe))


def bars_per_year(timeframe: str, calendar: str = "crypto") -> float:
    """Number of bars per year for annualization.

    crypto trades 24/7/365; equities ~252 sessions of 6.5h.
    """
    s = tf_seconds(timeframe)
    if calendar == "equities":
        if timeframe == "1w":
            return 52.0
        if s >= 86400:
            return 252.0 * 86400.0 / s
        return 252.0 * 6.5 * 3600.0 / s
    return 365.0 * 86400.0 / s
