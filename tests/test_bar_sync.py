"""Scanner bar synchronization: after a bar close, the whole cross-section must
evaluate the SAME freshly closed bar.

A laggard symbol (its new bar not yet published by the feed) is re-fetched
within the cycle; one that never heals is surfaced in ``last_laggards`` (so the
loops schedule an early rescan) while still being evaluated on its previous
bar.  Plain one-shot scans (``sync_to_bar=False``) never re-fetch.
"""
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from breakq.shared.config import EngineConfig
from breakq.application.scanning.scanner import Scanner

# Just after the 08:00-12:00 4h bar closed: the expected evaluation bar
# opens 08:00; a laggard still serves a window ending at the 04:00 bar.
_NOW = datetime(2026, 7, 3, 12, 0, 30, tzinfo=timezone.utc)
_FRESH_END = "2026-07-03 08:00"
_STALE_END = "2026-07-03 04:00"


def _window(end, n=100):
    idx = pd.date_range(end=pd.Timestamp(end, tz="UTC"), periods=n, freq="4h")
    close = np.linspace(100.0, 110.0, n)
    return pd.DataFrame({
        "open": close - 0.5, "high": close + 1.0, "low": close - 1.0,
        "close": close, "volume": np.full(n, 1000.0),
    }, index=idx)


class _LaggyProvider:
    """Serves the stale window until *heal_after* fetches of a symbol."""
    calendar = "24/7"
    clock_offset_s = 0.0

    def __init__(self, heal_after: int, lag_symbols=("LAGUSDT",)):
        self.heal_after = heal_after
        self.lag_symbols = set(lag_symbols)
        self.calls: dict[str, int] = {}

    def fetch_ohlcv(self, symbol, timeframe, limit):
        self.calls[symbol] = self.calls.get(symbol, 0) + 1
        lagging = (symbol in self.lag_symbols
                   and self.calls[symbol] <= self.heal_after)
        return _window(_STALE_END if lagging else _FRESH_END)


def _scanner(provider, **scan_over):
    cfg = EngineConfig()
    cfg.scan.symbols = ["FRESHUSDT", "LAGUSDT"]
    cfg.scan.bar_sync_retries = 2
    cfg.scan.bar_sync_backoff_s = 0.0
    for k, v in scan_over.items():
        setattr(cfg.scan, k, v)
    # no strategies: these tests exercise only the fetch/sync layer
    return Scanner(provider, [], cfg, clock=lambda: _NOW)


def test_laggard_is_refetched_until_the_expected_bar_arrives():
    provider = _LaggyProvider(heal_after=1)
    scanner = _scanner(provider)
    scanner.scan_once(sync_to_bar=True)
    # only the laggard was re-fetched, and it converged on the fresh bar
    assert provider.calls == {"FRESHUSDT": 1, "LAGUSDT": 2}
    assert scanner.last_laggards == set()
    assert scanner.last_frames["LAGUSDT"].index[-1] == \
        pd.Timestamp(_FRESH_END, tz="UTC")


def test_unhealed_laggard_is_surfaced_but_still_evaluated():
    provider = _LaggyProvider(heal_after=99)
    scanner = _scanner(provider)
    scanner.scan_once(sync_to_bar=True)
    assert provider.calls["LAGUSDT"] == 3            # initial + 2 retries
    assert scanner.last_laggards == {"LAGUSDT"}
    # evaluated anyway — on its previous bar
    assert scanner.last_frames["LAGUSDT"].index[-1] == \
        pd.Timestamp(_STALE_END, tz="UTC")


def test_plain_scan_never_refetches():
    provider = _LaggyProvider(heal_after=1)
    scanner = _scanner(provider)
    scanner.scan_once()                              # sync_to_bar=False
    assert provider.calls == {"FRESHUSDT": 1, "LAGUSDT": 1}
    assert scanner.last_laggards == set()


def test_expected_bar_follows_the_provider_clock_offset():
    # At UTC 10:00:30 a UTC-stamped feed expects the bar that opened 04:00
    # (08:00 is still forming), but a UTC+3 server (its clock reads 13:00:30,
    # stamping bars in server time) has already closed the bar it stamped
    # 08:00 — the expected stamp differs by a full bar.
    clock = lambda: datetime(2026, 7, 3, 10, 0, 30, tzinfo=timezone.utc)  # noqa: E731
    cfg = EngineConfig()
    cfg.scan.symbols = ["LAGUSDT"]

    naive = _LaggyProvider(heal_after=99)
    assert Scanner(naive, [], cfg, clock=clock)._expected_bar_open("4h") == \
        pd.Timestamp("2026-07-03 04:00", tz="UTC")

    shifted = _LaggyProvider(heal_after=99)
    shifted.clock_offset_s = 3 * 3600.0
    assert Scanner(shifted, [], cfg, clock=clock)._expected_bar_open("4h") == \
        pd.Timestamp("2026-07-03 08:00", tz="UTC")
