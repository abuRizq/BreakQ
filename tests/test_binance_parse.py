"""Regression test for Binance kline parsing (mocked HTTP, no network).

Guards against the pandas index-alignment trap: building the OHLCV frame
from string-typed Series with a RangeIndex while passing a DatetimeIndex
silently yields an all-NaN frame.
"""
import time

import pandas as pd

from breakq.infrastructure.data import BinanceProvider


class _FakeResponse:
    def __init__(self, payload):
        self.payload = payload
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class _FakeSession:
    """Serves `n` klines ending one closed bar ago, plus a forming candle."""

    headers: dict = {}

    def __init__(self, n=50, tf_ms=3600_000):
        now = int(time.time() * 1000)
        first_open = (now // tf_ms) * tf_ms - n * tf_ms
        self.klines = []
        for i in range(n + 1):  # last one is the still-forming candle
            ot = first_open + i * tf_ms
            px = 100.0 + i
            self.klines.append([
                ot, str(px), str(px + 1.0), str(px - 1.0), str(px + 0.5),
                str(1000.0 + i), ot + tf_ms - 1, "0", 10, "0", "0", "0",
            ])

    def get(self, url, params=None, timeout=None):
        limit = params.get("limit", 1000)
        end = params.get("endTime")
        rows = [k for k in self.klines if end is None or k[0] <= end]
        return _FakeResponse(rows[-limit:])


def test_klines_parse_to_floats_and_drop_forming_candle():
    provider = BinanceProvider(session=_FakeSession(n=50))
    df = provider.fetch_ohlcv("BTCUSDT", "1h", limit=40)
    assert len(df) == 40
    assert df.isna().sum().sum() == 0, "kline parsing must not produce NaNs"
    assert df["close"].iloc[-1] == 100.0 + 49 + 0.5  # forming candle (i=50) dropped
    assert df.index.tz is not None
    assert (df["high"] >= df["low"]).all()
    assert df.index.is_monotonic_increasing
