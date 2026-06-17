"""Timeframe utilities shared across the engine."""
from __future__ import annotations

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
