"""Candle hygiene (domain.candles.sanitize_ohlcv): the live feed's input gate.

A live window is untrusted input — these tests prove the sanitizer repairs
ordering/duplicates, drops corrupt rows and (crucially) removes a still-forming
candle that leaked through as closed, while leaving a clean window bit-for-bit
untouched and reporting everything it did in the audit.
"""
import numpy as np
import pandas as pd

from breakq.domain.candles import sanitize_ohlcv


def _window(n=10, tf="4h", end="2026-07-03 08:00"):
    """A well-formed n-bar OHLCV window of CLOSED 4h bars ending at *end*."""
    idx = pd.date_range(end=pd.Timestamp(end, tz="UTC"), periods=n, freq="4h")
    close = np.linspace(100.0, 110.0, n)
    df = pd.DataFrame({
        "open": close - 0.5, "high": close + 1.0, "low": close - 1.0,
        "close": close, "volume": np.full(n, 1000.0),
    }, index=idx)
    return df


# *end* bar opens 08:00 and closes 12:00; "now" 13:00 => every bar is closed.
_NOW = pd.Timestamp("2026-07-03 13:00", tz="UTC")


def test_clean_window_passes_untouched():
    df = _window()
    out, audit = sanitize_ohlcv(df, "BTCUSDT", "4h", now=_NOW)
    assert audit.clean and not audit.fatal
    pd.testing.assert_frame_equal(out, df)


def test_sorts_and_dedupes_keeping_the_last_revision():
    df = _window()
    shuffled = pd.concat([df.iloc[5:], df.iloc[:5]])          # out of order
    dup = df.iloc[[-1]].copy()
    dup.iloc[0, dup.columns.get_loc("close")] = 999.0          # venue revision
    dup.iloc[0, dup.columns.get_loc("high")] = 1000.0
    messy = pd.concat([shuffled, dup])
    out, audit = sanitize_ohlcv(messy, "BTCUSDT", "4h", now=_NOW)
    assert out.index.is_monotonic_increasing
    assert not out.index.has_duplicates
    assert out["close"].iloc[-1] == 999.0                      # kept the LAST
    assert any("sorted" in i for i in audit.issues)
    assert any("duplicate" in i for i in audit.issues)


def test_corrupt_rows_are_dropped():
    df = _window()
    df.iloc[2, df.columns.get_loc("close")] = np.nan           # NaN row
    df.iloc[4, df.columns.get_loc("low")] = -5.0               # non-positive
    df.iloc[6, df.columns.get_loc("high")] = df["low"].iloc[6] - 10  # high < low
    out, audit = sanitize_ohlcv(df, "BTCUSDT", "4h", now=_NOW)
    assert audit.dropped_rows == 3
    assert len(out) == len(df) - 3
    assert not out[["open", "high", "low", "close"]].isna().any().any()


def test_forming_candle_is_dropped():
    # last bar opens 12:00 (closes 16:00) but "now" is 13:00 => still forming
    df = _window(end="2026-07-03 12:00")
    out, audit = sanitize_ohlcv(df, "BTCUSDT", "4h", now=_NOW)
    assert audit.dropped_forming == 1
    assert out.index[-1] == pd.Timestamp("2026-07-03 08:00", tz="UTC")
    # without a clock (historical window) the guard is skipped
    out2, audit2 = sanitize_ohlcv(df, "BTCUSDT", "4h")
    assert audit2.dropped_forming == 0 and len(out2) == len(df)


def test_clock_offset_shifts_the_forming_verdict():
    # Bars stamped by a UTC+3 server: the bar stamped 12:00 server-time closes
    # 16:00 SERVER = 13:00 UTC.  At UTC 13:30 it IS closed — but only the
    # offset-aware check can know that.
    df = _window(end="2026-07-03 12:00")
    now = pd.Timestamp("2026-07-03 13:30", tz="UTC")
    out_naive, audit_naive = sanitize_ohlcv(df, "BTCUSD", "4h", now=now)
    assert audit_naive.dropped_forming == 1                    # naive: dropped
    out_off, audit_off = sanitize_ohlcv(df, "BTCUSD", "4h", now=now,
                                        clock_offset_s=3 * 3600.0)
    assert audit_off.dropped_forming == 0                      # offset-aware: kept
    assert len(out_off) == len(df)


def test_gaps_are_counted_but_not_fatal():
    df = _window(n=10).drop(index=_window(n=10).index[[3, 4]])
    out, audit = sanitize_ohlcv(df, "EURUSD", "4h", now=_NOW)
    assert audit.gaps == 2 and not audit.fatal
    assert len(out) == 8


def test_fatal_on_empty_or_missing_columns():
    _, audit = sanitize_ohlcv(_window().iloc[0:0], "X", "4h", now=_NOW)
    assert audit.fatal == "empty frame"
    _, audit2 = sanitize_ohlcv(_window().drop(columns=["volume"]), "X", "4h")
    assert "missing column" in audit2.fatal
