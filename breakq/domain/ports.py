"""Domain ports — the abstractions the outer layers implement.

The application depends on these; concrete adapters live in
``breakq.infrastructure`` and need only be *structurally* compatible (the
Protocols are used for typing/documentation, not runtime isinstance checks).

``DataProvider``/``DataError`` are relocated here verbatim from the old
``breakq.data.base`` (which now re-exports them for the provider modules).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Protocol

import pandas as pd

if TYPE_CHECKING:
    from breakq.domain.models import Position, Signal, Trade


class DataError(Exception):
    """Raised when data fetching fails."""
    pass


class DataProvider:
    calendar: str

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        start: Optional[pd.Timestamp] = None,
        end: Optional[pd.Timestamp] = None,
    ) -> pd.DataFrame:
        """Fetch OHLCV bars.

        Args:
            symbol:    Trading pair / ticker.
            timeframe: Bar interval string (e.g. '4h', '1d').
            limit:     Maximum number of bars to return when *start* / *end*
                       are not given (last N bars).  Providers MAY fetch more
                       when date bounds are supplied and then slice.
            start:     Inclusive lower bound (UTC). If provided the provider
                       returns bars with index >= start.
            end:       Inclusive upper bound (UTC). If provided the provider
                       returns bars with index <= end.
        """
        raise NotImplementedError


class Notifier(Protocol):
    """Sink for emitted signals (console / JSONL / webhook / fan-out)."""

    def notify(self, sig: "Signal") -> None: ...


class LedgerSink(Protocol):
    """Append-only analytical-ledger sink (the JSONL writer abstraction)."""

    def write(self, row: dict) -> None: ...
    def flush(self) -> None: ...
    def close(self) -> None: ...

    @property
    def rows_written(self) -> int: ...


class SignalStorePort(Protocol):
    """Persistent store backing live dedup/cooldown + paper-trader state."""

    def insert_signal(self, sig: "Signal") -> None: ...
    def has_recent_signal(self, symbol: str, strategy: str, direction: str,
                          since_iso: str) -> bool: ...
    def insert_trade(self, trade: "Trade") -> None: ...
    def save_positions(self, positions: list["Position"]) -> None: ...
    def load_positions(self) -> list["Position"]: ...
    def kv_set(self, key: str, value: str) -> None: ...
    def kv_get(self, key: str, default: str | None = None) -> str | None: ...
    def close(self) -> None: ...


class FundamentalGate(Protocol):
    """Pre-trade fundamental/news gate (event blackout + sentiment veto).

    The concrete ``FilterDecision`` return type lives with the adapter in
    ``breakq.infrastructure.fundamentals`` and is duck-typed by callers.
    """

    enabled: bool
    calendar: object

    def evaluate(self, symbol: str, direction: str, ts) -> object: ...
