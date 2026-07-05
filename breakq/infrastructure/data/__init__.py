"""Data providers for BreakQ.

All providers implement DataProvider.fetch_ohlcv with optional *start* / *end*
UTC-aware Timestamps.  When date bounds are given they take priority over the
*limit* argument for the returned window.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Optional

import pandas as pd
import requests

from .base import DataError, DataProvider
from .mt5 import MT5Provider

log = logging.getLogger(__name__)


def _tf_to_ms(timeframe: str) -> int:
    """Convert a timeframe string like '4h', '1d' to milliseconds."""
    units = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}
    unit = timeframe[-1]
    qty = int(timeframe[:-1])
    return qty * units[unit]


class BinanceProvider(DataProvider):
    """Binance **spot** REST API provider (api/v3 klines)."""

    KLINES_URL = "https://api.binance.com/api/v3/klines"
    market = "spot"

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()
        self.calendar = "24/7"

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        start: Optional[pd.Timestamp] = None,
        end: Optional[pd.Timestamp] = None,
    ) -> pd.DataFrame:
        url = self.KLINES_URL
        all_klines: list = []

        # Convert date bounds to millisecond epoch for Binance API
        start_ms = int(start.timestamp() * 1000) if start is not None else None
        end_ms = int(end.timestamp() * 1000) if end is not None else None

        # When both bounds are known we can estimate bars needed; otherwise
        # fall back to the plain *limit* walk.
        use_date_range = start_ms is not None or end_ms is not None

        if use_date_range:
            # Fetch everything in the window page-by-page forward
            cursor_start = start_ms
            while True:
                params: dict = {"symbol": symbol, "interval": timeframe, "limit": 1000}
                if cursor_start is not None:
                    params["startTime"] = cursor_start
                if end_ms is not None:
                    params["endTime"] = end_ms
                try:
                    resp = self.session.get(url, params=params)
                    resp.raise_for_status()
                except Exception as e:
                    raise DataError(f"Binance fetch failed: {e}") from e
                data = resp.json()
                if not data:
                    break
                all_klines.extend(data)
                if len(data) < 1000:
                    break
                # Advance cursor past the last fetched bar
                cursor_start = data[-1][0] + _tf_to_ms(timeframe)
                if end_ms is not None and cursor_start > end_ms:
                    break
        else:
            # Original behaviour: walk backwards from now fetching *limit* bars
            rem = limit + 1
            end_time = None
            while rem > 0:
                batch = min(rem, 1000)
                params = {"symbol": symbol, "interval": timeframe, "limit": batch}
                if end_time is not None:
                    params["endTime"] = end_time
                try:
                    resp = self.session.get(url, params=params)
                    resp.raise_for_status()
                except Exception as e:
                    raise DataError(f"Binance fetch failed: {e}") from e
                data = resp.json()
                if not data:
                    break
                all_klines = data + all_klines
                rem -= len(data)
                end_time = data[0][0] - 1
                if len(data) < batch:
                    break

        if not all_klines:
            raise DataError(f"No data returned for {symbol}")

        df = pd.DataFrame(all_klines, columns=[
            "open_time", "open", "high", "low", "close", "volume",
            "close_time", "qav", "num_trades", "tbbav", "tbqav", "ignore"
        ])

        df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        df.set_index("open_time", inplace=True)

        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = df[col].astype(float)

        # Drop the still-open (current) bar when no end bound was supplied
        if end_ms is None:
            now_ms = int(time.time() * 1000)
            if int(df["close_time"].iloc[-1]) > now_ms:
                df = df.iloc[:-1]

        df = df[["open", "high", "low", "close", "volume"]]

        if use_date_range:
            return df
        return df.tail(limit)


class BinanceFuturesProvider(BinanceProvider):
    """Binance **USD-M perpetual futures** REST API provider (fapi/v1 klines).

    The authentic data feed for the futures/margin simulator
    (``execution.futures.enabled``).  The fapi kline payload is the same 12-field
    array as spot, so only the endpoint changes; perpetual symbols use the same
    ``BTCUSDT`` ticker form.  Funding is modelled by a configurable rate in the
    execution layer rather than fetched here, keeping backtests deterministic and
    offline-replayable from the kline cache.
    """

    KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"
    market = "futures"


class YahooProvider(DataProvider):
    """Yahoo Finance data provider."""

    def __init__(self):
        self.calendar = "NYSE"

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        start: Optional[pd.Timestamp] = None,
        end: Optional[pd.Timestamp] = None,
    ) -> pd.DataFrame:
        import yfinance as yf
        try:
            tf_map = {"1d": "1d", "1h": "60m"}
            interval = tf_map.get(timeframe, "1d")

            yf_kwargs: dict = {"interval": interval, "progress": False}
            if start is not None or end is not None:
                if start is not None:
                    yf_kwargs["start"] = start.strftime("%Y-%m-%d")
                if end is not None:
                    yf_kwargs["end"] = end.strftime("%Y-%m-%d")
            else:
                yf_kwargs["period"] = "max"

            df = yf.download(symbol, **yf_kwargs)
            if df.empty:
                raise DataError(f"No data for {symbol}")

            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.droplevel(1)
            df.columns = [c.lower() for c in df.columns]

            if df.index.tz is None:
                df.index = df.index.tz_localize("UTC")
            else:
                df.index = df.index.tz_convert("UTC")

            df = df[["open", "high", "low", "close", "volume"]]
            if start is None and end is None:
                df = df.tail(limit)
            return df
        except DataError:
            raise
        except Exception as e:
            raise DataError(f"Yahoo fetch failed: {e}") from e


class SyntheticProvider(DataProvider):
    """Provider that generates synthetic price data for testing."""

    def __init__(self, seed: int | None = None):
        self.calendar = "24/7"
        self.seed = seed

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        start: Optional[pd.Timestamp] = None,
        end: Optional[pd.Timestamp] = None,
    ) -> pd.DataFrame:
        import numpy as np

        rng = np.random.default_rng(self.seed)

        # Determine index
        if start is not None and end is not None:
            freq = timeframe.replace("h", "H").replace("d", "D").replace("m", "T")
            idx = pd.date_range(start=start, end=end, freq=freq, tz="UTC")
            n = len(idx)
            if n == 0:
                raise DataError(f"SyntheticProvider: end ({end}) is before start ({start})")
        elif start is not None:
            freq = timeframe.replace("h", "H").replace("d", "D").replace("m", "T")
            idx = pd.date_range(start=start, periods=limit, freq=freq, tz="UTC")
            n = limit
        elif end is not None:
            freq = timeframe.replace("h", "H").replace("d", "D").replace("m", "T")
            idx = pd.date_range(end=end, periods=limit, freq=freq, tz="UTC")
            n = limit
        else:
            # Latest-window path: emit well-formed CLOSED candles — spaced by
            # the *requested* timeframe and stamped (by open) on bar-clock
            # boundaries, ending at the newest closed bar.  The live hygiene
            # gate (domain.candles) rightly rejects a bar stamped "now": it
            # would still be forming.
            from breakq.shared.timeframes import tf_seconds
            step_s = tf_seconds(timeframe)
            now_s = int(pd.Timestamp.now(tz="UTC").timestamp())
            last_open_s = (now_s // step_s) * step_s - step_s
            idx = pd.date_range(end=pd.Timestamp(last_open_s, unit="s", tz="UTC"),
                                periods=limit, freq=pd.Timedelta(seconds=step_s))
            n = limit

        steps = rng.standard_normal(n) * 0.01
        prices = 100.0 * np.exp(np.cumsum(steps))

        df = pd.DataFrame(index=idx, columns=["open", "high", "low", "close", "volume"])
        df["close"] = prices
        df["open"] = df["close"].shift(1).fillna(100.0)
        df["high"] = df[["open", "close"]].max(axis=1) * (
            1 + np.abs(rng.standard_normal(n)) * 0.005
        )
        df["low"] = df[["open", "close"]].min(axis=1) * (
            1 - np.abs(rng.standard_normal(n)) * 0.005
        )
        df["volume"] = rng.lognormal(10, 1, n)
        return df


class _WrappingProvider(DataProvider):
    """Shared delegation surface for providers that decorate another provider.

    Forwards the ``DataProvider`` attributes every wrapper must preserve —
    ``calendar``, the ``market`` cache namespace, and the ``clock_offset_s``
    bar-clock offset — so concrete wrappers add only their own behavior.
    """

    def __init__(self, provider: DataProvider):
        self.provider = provider
        self.calendar = getattr(provider, "calendar", "24/7")
        self.market = getattr(provider, "market", "")

    @property
    def clock_offset_s(self) -> float:
        """The wrapped provider's bar-stamping clock offset (see DataProvider)."""
        return getattr(self.provider, "clock_offset_s", 0.0)


class SymbolMappedProvider(_WrappingProvider):
    """Presents the wrapped provider's data under the *execution venue's* tickers.

    The hybrid signal-feed architecture: signals are computed on the highest-
    quality feed available (e.g. ``binance_futures`` real-volume klines) while
    orders route to the venue that must execute them (e.g. FTMO via MT5),
    whose tickers differ (``BTCUSD`` vs ``BTCUSDT``).  The whole engine —
    scanner, backtester, live trader, broker — speaks the venue ticker
    everywhere; this adapter alone translates a fetch of ``BTCUSD`` into a
    fetch of ``BTCUSDT`` on the wrapped feed.  Configured by
    ``scan.symbol_map`` (``{venue_symbol: feed_symbol}``); an unmapped symbol
    passes through unchanged, and an empty map is the identity.
    """

    def __init__(self, provider: DataProvider, mapping: dict | None):
        super().__init__(provider)
        self.mapping = dict(mapping or {})

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        start: Optional[pd.Timestamp] = None,
        end: Optional[pd.Timestamp] = None,
    ) -> pd.DataFrame:
        feed_symbol = self.mapping.get(symbol, symbol)
        return self.provider.fetch_ohlcv(
            feed_symbol, timeframe, limit, start=start, end=end
        )

    def __getattr__(self, name: str):
        # Expose only capabilities the wrapped provider actually has, so
        # callers' capability probes (e.g. the live preflight checking for an
        # mt5-style ``warmup``) stay honest through the wrap.  ``warmup`` is
        # served with symbol translation both ways (per-symbol readiness comes
        # back keyed by the venue ticker); everything else delegates as-is.
        if name == "provider":
            raise AttributeError(name)  # guard __init__/copy edge cases
        inner = getattr(self.provider, name)
        if name != "warmup":
            return inner

        def warmup(symbols: list, timeframe: str, bars: int) -> dict:
            feed_syms = [self.mapping.get(s, s) for s in symbols]
            reverse = dict(zip(feed_syms, symbols))
            report = inner(feed_syms, timeframe, bars) or {}
            return {reverse.get(k, k): v for k, v in report.items()}

        return warmup


class CachedProvider(_WrappingProvider):
    """Wraps another provider and caches data locally."""

    def __init__(self, provider: DataProvider, cache_dir: str):
        super().__init__(provider)
        self.cache_dir = cache_dir
        # Namespace the cache by market so futures (fapi) klines never collide
        # with cached spot (api/v3) klines under the same symbol/timeframe key.
        # Spot keeps the bare key so pre-existing caches stay valid.
        market = self.market
        self._market_tag = f"_{market}" if market and market != "spot" else ""

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        start: Optional[pd.Timestamp] = None,
        end: Optional[pd.Timestamp] = None,
    ) -> pd.DataFrame:
        os.makedirs(self.cache_dir, exist_ok=True)
        safe_sym = symbol.replace("/", "_").replace("-", "_")

        # Include date bounds in the cache key so different ranges don't collide
        date_tag = ""
        if start is not None:
            date_tag += f"_from{start.strftime('%Y%m%d')}"
        if end is not None:
            date_tag += f"_to{end.strftime('%Y%m%d')}"

        cache_path = os.path.join(
            self.cache_dir, f"{safe_sym}_{timeframe}{self._market_tag}{date_tag}.pkl"
        )

        df = None
        if os.path.exists(cache_path):
            try:
                cached = pd.read_pickle(cache_path)
                # Only reuse cache when no date bounds (plain limit-based) or
                # when date bounds match exactly (same filename guarantees that).
                if start is not None or end is not None:
                    df = cached  # exact key match
                elif len(cached) >= limit:
                    df = cached.tail(limit)
            except Exception as e:
                log.debug("Cache read failed: %s", e)

        if df is None:
            df = self.provider.fetch_ohlcv(symbol, timeframe, limit, start=start, end=end)
            try:
                df.to_pickle(cache_path)
            except Exception as e:
                log.debug("Cache write failed: %s", e)

        return df


__all__ = [
    "BinanceProvider",
    "BinanceFuturesProvider",
    "CachedProvider",
    "DataError",
    "DataProvider",
    "MT5Provider",
    "SymbolMappedProvider",
    "SyntheticProvider",
    "YahooProvider",
]
