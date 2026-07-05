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
    from breakq.domain.execution.orders import (
        AccountSnapshot, OrderReport, OrderRequest, SymbolFilters,
    )


class DataError(Exception):
    """Raised when data fetching fails."""
    pass


class DataProvider:
    calendar: str
    # Seconds the provider's bar-stamping clock runs AHEAD of UTC (0 for UTC
    # venues like Binance).  An MT5 broker server stamps bars in its own
    # timezone, so its bars open/close on UTC boundaries shifted by this
    # amount; the scanner's staleness/bar-sync math and the cycle scheduler
    # shift by it.  Providers that can estimate it (mt5) overwrite the
    # instance attribute; best-effort, always safe at the 0.0 default.
    clock_offset_s: float = 0.0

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


class Broker:
    """The live-trading execution port: place/cancel/query REAL orders against a
    venue.  Concrete adapters (``infrastructure.broker.binance_futures`` for the
    real USD-M exchange, ``infrastructure.broker.fake`` for a deterministic
    in-memory exchange used by dry-run + tests) implement this surface.

    Contract every adapter MUST honour so the OMS/LiveTrader can rely on it:

      * Methods raise ``BrokerError`` subclasses, never a raw ``requests`` /
        transport exception.  ``TransientBrokerError`` is retryable; ``AuthError``
        / ``OrderRejected`` are not (the adapter owns its own retry/backoff so the
        application layer sees a single resolved outcome).
      * ``place_order`` is **idempotent on ``client_order_id``** — re-sending a
        request that already exists returns the existing order rather than
        creating a second one (the safety net behind at-least-once delivery).
      * ``account_snapshot`` is the single source of truth for equity/positions;
        the LiveTrader reconciles to it every cycle.
    """

    #: A human label for logs / the dry-run banner ("binance_futures", "fake").
    name: str = "broker"
    #: True for an adapter that moves REAL capital (gates the confirmation prompt).
    is_live: bool = False
    #: Seconds the VENUE's day-anchor clock runs ahead of UTC, or None when the
    #: adapter cannot tell.  A prop firm's daily loss line resets at the
    #: *server's* midnight (FTMO: CE/CEST), which the hybrid signal-feed book
    #: decouples from the data provider's bar clock (a binance feed stays UTC
    #: while the venue day runs UTC+2/+3) — the live loss guard anchors its
    #: daily rollover on THIS clock, falling back to the data provider's when
    #: None.  Adapters that can estimate it (mt5) override; a genuinely-UTC
    #: venue (binance) declares 0.0 explicitly.
    clock_offset_s: float | None = None

    def server_time_ms(self) -> int:
        """Exchange server time in epoch milliseconds (for clock-skew checks)."""
        raise NotImplementedError

    def exchange_filters(self, symbol: str) -> "SymbolFilters":
        """The lot-size / tick-size / min-notional trading rules for *symbol*."""
        raise NotImplementedError

    def set_leverage(self, symbol: str, leverage: int) -> None:
        """Set account leverage for *symbol* (no-op if already set)."""
        raise NotImplementedError

    def account_snapshot(self) -> "AccountSnapshot":
        """Collateral, equity, open positions and resting orders, atomically."""
        raise NotImplementedError

    def open_orders(self, symbol: Optional[str] = None) -> list["OrderReport"]:
        """All resting (open) orders, optionally filtered to one symbol."""
        raise NotImplementedError

    def place_order(self, req: "OrderRequest") -> "OrderReport":
        """Submit one order (idempotent on ``req.client_order_id``)."""
        raise NotImplementedError

    def cancel_order(self, symbol: str, client_order_id: str) -> "OrderReport":
        """Cancel one resting order by its client id (already-gone is not fatal)."""
        raise NotImplementedError

    def cancel_all(self, symbol: str) -> None:
        """Cancel every resting order for *symbol* (OCO cleanup / flatten)."""
        raise NotImplementedError

    def settle_marks(self, prices: dict) -> list["OrderReport"]:
        """Advance a *simulated* exchange with new ``{symbol: mark}`` prices,
        firing any resting orders the moves trigger, and return the resulting
        fills.  A real venue settles its own marks, so the default is a no-op
        returning no fills; only the in-memory dry-run broker overrides it.  This
        keeps the LiveTrader free of any ``if dry_run`` broker-type special case.
        """
        return []


class FundamentalGate(Protocol):
    """Pre-trade fundamental/news gate (event blackout + sentiment veto).

    The concrete ``FilterDecision`` return type lives with the adapter in
    ``breakq.infrastructure.fundamentals`` and is duck-typed by callers.
    """

    enabled: bool
    calendar: object

    def evaluate(self, symbol: str, direction: str, ts) -> object: ...
