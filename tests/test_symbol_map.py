"""SymbolMappedProvider — the hybrid signal-feed adapter.

The engine (scanner/backtester/live trader/broker) speaks the execution
venue's tickers while the wrapped provider serves the mapped signal-feed
symbols (e.g. signal on binance BTCUSDT, execute FTMO BTCUSD).  An empty map
must be byte-for-byte identity, and the provider surface (clock offset, cache
market namespace, mt5-style warmup) must survive the wrap.
"""
from __future__ import annotations

import pandas as pd

from breakq.infrastructure.data import SymbolMappedProvider
from breakq.interface.cli import make_provider
from breakq.shared.config import EngineConfig


class _StubProvider:
    calendar = "24/7"
    market = "futures"
    clock_offset_s = 7200.0

    def __init__(self):
        self.calls = []

    def fetch_ohlcv(self, symbol, timeframe, limit, start=None, end=None):
        self.calls.append((symbol, timeframe, limit, start, end))
        idx = pd.date_range("2026-01-01", periods=3, freq="4h", tz="UTC")
        return pd.DataFrame(
            {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10.0},
            index=idx,
        )

    def warmup(self, symbols, timeframe, bars):
        return {s: {"bars": bars} for s in symbols}


def test_mapped_symbol_is_translated_for_the_feed():
    inner = _StubProvider()
    p = SymbolMappedProvider(inner, {"BTCUSD": "BTCUSDT"})
    df = p.fetch_ohlcv("BTCUSD", "4h", 100)
    assert inner.calls[0][0] == "BTCUSDT"
    assert len(df) == 3


def test_unmapped_symbol_passes_through_and_empty_map_is_identity():
    inner = _StubProvider()
    p = SymbolMappedProvider(inner, {"BTCUSD": "BTCUSDT"})
    p.fetch_ohlcv("ETHUSD", "4h", 50)
    assert inner.calls[-1][0] == "ETHUSD"

    identity = SymbolMappedProvider(_StubProvider(), {})
    identity.fetch_ohlcv("SOLUSD", "4h", 10)
    assert identity.provider.calls[-1][0] == "SOLUSD"


def test_provider_surface_survives_the_wrap():
    p = SymbolMappedProvider(_StubProvider(), {"BTCUSD": "BTCUSDT"})
    # CachedProvider keys its namespace off `market`; the scheduler off the
    # clock offset — both must delegate.
    assert p.market == "futures"
    assert p.clock_offset_s == 7200.0
    assert p.calendar == "24/7"


def test_warmup_translates_both_ways():
    p = SymbolMappedProvider(_StubProvider(), {"BTCUSD": "BTCUSDT"})
    report = p.warmup(["BTCUSD", "ETHUSD"], "4h", 420)
    # Inner saw feed symbols; the report comes back keyed by venue tickers.
    assert set(report) == {"BTCUSD", "ETHUSD"}


def test_warmup_absent_on_inner_is_absent_on_wrapper():
    class _NoWarmupProvider:
        calendar = "24/7"
        market = "futures"

    p = SymbolMappedProvider(_NoWarmupProvider(), {"BTCUSD": "BTCUSDT"})
    # The live preflight probes `getattr(provider, "warmup", None)` to decide
    # whether the feed supports pre-warming — the wrapper must not fake it.
    assert getattr(p, "warmup", None) is None


def test_make_provider_wraps_only_when_map_is_set():
    cfg = EngineConfig()
    cfg.scan.symbol_map = {}
    assert not isinstance(make_provider("synthetic", cfg), SymbolMappedProvider)

    cfg.scan.symbol_map = {"BTCUSD": "BTCUSDT"}
    wrapped = make_provider("synthetic", cfg)
    assert isinstance(wrapped, SymbolMappedProvider)
