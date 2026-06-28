"""Order value objects, exchange symbol filters, and the broker error model.

This module is the *vocabulary* of the live-execution layer — the pure,
IO-free data types the OMS produces and the broker adapters consume.  It lives
in the domain (stdlib + dataclasses only) so the application/OMS never depends
on any concrete exchange.

The single most safety-critical piece here is :class:`SymbolFilters`: rounding a
quantity or price to the exchange's lot-size / tick-size grid.  We use
``decimal.Decimal`` throughout, never binary floats — ``0.1 + 0.2`` style drift
is exactly what makes an exchange reject an order with ``-1111 Precision is over
the maximum`` or silently mis-size real money.  Quantities round *down* to the
step (never buy/sell more than intended); prices round to the nearest tick, with
a protective bias available for stop orders.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation
from enum import Enum
from typing import Optional


# ── enums ────────────────────────────────────────────────────────────────────
class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def opposite(self) -> "OrderSide":
        return OrderSide.SELL if self is OrderSide.BUY else OrderSide.BUY

    @classmethod
    def for_entry(cls, direction: str) -> "OrderSide":
        """The side that OPENS a position in *direction* ("long"/"short")."""
        return cls.BUY if direction == "long" else cls.SELL

    @classmethod
    def for_exit(cls, direction: str) -> "OrderSide":
        """The side that CLOSES a position in *direction*."""
        return cls.SELL if direction == "long" else cls.BUY


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP_MARKET = "STOP_MARKET"
    TAKE_PROFIT_MARKET = "TAKE_PROFIT_MARKET"


class TimeInForce(str, Enum):
    GTC = "GTC"   # good-til-canceled
    IOC = "IOC"   # immediate-or-cancel
    FOK = "FOK"   # fill-or-kill
    GTX = "GTX"   # post-only (good-til-crossing)


class WorkingType(str, Enum):
    """Trigger price reference for stop/take-profit orders.  MARK_PRICE is the
    safer default for protective stops (it cannot be wicked by a single thin
    print on the order book the way the last/contract price can)."""
    MARK_PRICE = "MARK_PRICE"
    CONTRACT_PRICE = "CONTRACT_PRICE"


class OrderStatus(str, Enum):
    NEW = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"

    @property
    def is_open(self) -> bool:
        return self in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)

    @property
    def is_terminal(self) -> bool:
        return not self.is_open


class OrderRole(str, Enum):
    """Why the OMS created an order — drives reconciliation and OCO cleanup."""
    ENTRY = "entry"
    STOP = "stop"
    TAKE_PROFIT = "take_profit"
    FLATTEN = "flatten"


# ── exchange symbol filters (the rounding grid) ──────────────────────────────
def _D(value) -> Decimal:
    """Decimal from anything, via str() so a float's binary noise is dropped."""
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:  # pragma: no cover
        raise ValueError(f"cannot convert {value!r} to Decimal") from exc


def _quantize_to_step(value: Decimal, step: Decimal, rounding: str) -> Decimal:
    """Round *value* to a whole multiple of *step* using *rounding* mode."""
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=rounding) * step


@dataclass(frozen=True)
class SymbolFilters:
    """The exchange trading rules for one symbol (a subset of Binance
    ``exchangeInfo``).  Everything an order MUST satisfy to be accepted:

      * ``tick_size``    — price increment (PRICE_FILTER.tickSize)
      * ``step_size``    — quantity increment (LOT_SIZE.stepSize)
      * ``min_qty``      — smallest tradeable quantity (LOT_SIZE.minQty)
      * ``max_qty``      — largest single-order quantity (LOT_SIZE.maxQty)
      * ``min_notional`` — smallest order value in quote currency (MIN_NOTIONAL)

    All comparisons/rounding go through Decimal; the public methods return plain
    floats (what the rest of the engine speaks) but are exact on the grid.
    """
    symbol: str
    tick_size: Decimal = Decimal("0.01")
    step_size: Decimal = Decimal("0.001")
    min_qty: Decimal = Decimal("0")
    max_qty: Decimal = Decimal("1000000000")
    min_notional: Decimal = Decimal("0")

    def __post_init__(self):
        # Coerce any float/str inputs to Decimal exactly once, at the boundary.
        object.__setattr__(self, "tick_size", _D(self.tick_size))
        object.__setattr__(self, "step_size", _D(self.step_size))
        object.__setattr__(self, "min_qty", _D(self.min_qty))
        object.__setattr__(self, "max_qty", _D(self.max_qty))
        object.__setattr__(self, "min_notional", _D(self.min_notional))

    # -- quantity ----------------------------------------------------------
    def round_qty(self, qty: float) -> float:
        """Round *qty* DOWN to the lot step and clamp to max_qty.  Down so we
        never size larger than the risk model intended."""
        q = _quantize_to_step(_D(qty), self.step_size, ROUND_DOWN)
        if self.max_qty > 0 and q > self.max_qty:
            q = _quantize_to_step(self.max_qty, self.step_size, ROUND_DOWN)
        return float(max(q, Decimal("0")))

    # -- price -------------------------------------------------------------
    def round_price(self, price: float, *, bias: str = "nearest") -> float:
        """Round *price* to a valid tick.  ``bias`` controls the direction used
        for protective orders: "down" (floor), "up" (ceil) or "nearest"."""
        mode = {"down": ROUND_DOWN, "up": ROUND_UP, "nearest": ROUND_HALF_UP}[bias]
        p = _quantize_to_step(_D(price), self.tick_size, mode)
        return float(p)

    def round_stop_price(self, price: float, side: "OrderSide") -> float:
        """Round a protective trigger to a tick with a *protective* bias: a SELL
        stop (long protection, below market) rounds DOWN so the stop never lands
        above where it was placed; a BUY stop (short protection, above market)
        rounds UP.  Both keep the stop on the safe side of the requested level."""
        return self.round_price(price, bias="down" if side is OrderSide.SELL else "up")

    # -- validation --------------------------------------------------------
    def meets_min_qty(self, qty: float) -> bool:
        return _D(qty) >= self.min_qty and _D(qty) > 0

    def meets_min_notional(self, qty: float, price: float) -> bool:
        if self.min_notional <= 0:
            return True
        return _D(qty) * _D(price) >= self.min_notional

    def is_tradeable(self, qty: float, price: float) -> bool:
        """True iff *qty* @ *price* satisfies BOTH the lot-size and min-notional
        floors — the gate the OMS uses to decide an order is large enough to send."""
        return self.meets_min_qty(qty) and self.meets_min_notional(qty, price)


# ── order request / report ───────────────────────────────────────────────────
@dataclass(frozen=True)
class OrderRequest:
    """An intent to place one order.  Immutable; the broker echoes back an
    :class:`OrderReport`.  ``client_order_id`` is the idempotency key — a retry
    that reuses the same id can never double-fill (the exchange rejects the
    duplicate), which is the cornerstone of safe at-least-once order placement.
    """
    symbol: str
    side: OrderSide
    type: OrderType
    quantity: float = 0.0
    price: Optional[float] = None          # required for LIMIT
    stop_price: Optional[float] = None     # trigger for STOP_MARKET / TAKE_PROFIT_MARKET
    reduce_only: bool = False              # may only shrink/close an existing position
    close_position: bool = False           # STOP/TP that closes the WHOLE position (no qty)
    time_in_force: Optional[TimeInForce] = None
    working_type: WorkingType = WorkingType.MARK_PRICE
    client_order_id: str = ""
    role: OrderRole = OrderRole.ENTRY
    signal_id: str = ""                    # links the order back to the originating Signal

    def __post_init__(self):
        if self.close_position and self.reduce_only:
            # closePosition already implies reduce-only on Binance and the two
            # flags together are rejected; fail loud here, not at the venue.
            raise ValueError("close_position and reduce_only are mutually exclusive")
        if self.type is OrderType.LIMIT and self.price is None:
            raise ValueError("LIMIT order requires a price")
        if self.type in (OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET) \
                and self.stop_price is None:
            raise ValueError(f"{self.type.value} requires a stop_price")
        if not self.close_position and self.quantity <= 0:
            raise ValueError("quantity must be positive unless close_position is set")

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "side": self.side.value,
            "type": self.type.value,
            "quantity": self.quantity,
            "price": self.price,
            "stop_price": self.stop_price,
            "reduce_only": self.reduce_only,
            "close_position": self.close_position,
            "time_in_force": self.time_in_force.value if self.time_in_force else None,
            "working_type": self.working_type.value,
            "client_order_id": self.client_order_id,
            "role": self.role.value,
            "signal_id": self.signal_id,
        }


@dataclass(frozen=True)
class OrderReport:
    """The exchange's view of an order at a point in time."""
    symbol: str
    client_order_id: str
    exchange_order_id: str
    side: OrderSide
    type: OrderType
    status: OrderStatus
    orig_qty: float
    executed_qty: float = 0.0
    avg_price: float = 0.0
    stop_price: Optional[float] = None
    reduce_only: bool = False
    close_position: bool = False
    role: OrderRole = OrderRole.ENTRY
    ts: Optional[datetime] = None
    raw: dict = field(default_factory=dict)

    @property
    def is_open(self) -> bool:
        return self.status.is_open

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "client_order_id": self.client_order_id,
            "exchange_order_id": self.exchange_order_id,
            "side": self.side.value,
            "type": self.type.value,
            "status": self.status.value,
            "orig_qty": self.orig_qty,
            "executed_qty": self.executed_qty,
            "avg_price": self.avg_price,
            "stop_price": self.stop_price,
            "reduce_only": self.reduce_only,
            "close_position": self.close_position,
            "role": self.role.value,
            "ts": self.ts.isoformat() if self.ts else None,
        }


# ── account / position snapshot (the exchange's truth) ───────────────────────
@dataclass(frozen=True)
class BrokerPosition:
    """An open position as the exchange reports it.  ``qty`` is SIGNED:
    positive = long, negative = short, 0 = flat."""
    symbol: str
    qty: float
    entry_price: float
    mark_price: float = 0.0
    leverage: float = 1.0
    unrealized_pnl: float = 0.0
    liquidation_price: float = 0.0

    @property
    def is_flat(self) -> bool:
        return abs(self.qty) <= 0.0

    @property
    def direction(self) -> str:
        return "long" if self.qty > 0 else "short" if self.qty < 0 else "flat"

    @property
    def notional(self) -> float:
        px = self.mark_price or self.entry_price
        return abs(self.qty) * float(px)


@dataclass(frozen=True)
class Balance:
    asset: str
    wallet_balance: float
    available_balance: float


@dataclass(frozen=True)
class AccountSnapshot:
    """A consistent snapshot of the account: collateral, equity, positions and
    resting orders — the single source of truth the live trader reconciles to.
    ``equity`` already includes unrealized PnL (wallet + Σ uPnL)."""
    ts: datetime
    total_wallet_balance: float
    available_balance: float
    equity: float
    positions: dict = field(default_factory=dict)      # symbol -> BrokerPosition
    open_orders: tuple = ()                              # tuple[OrderReport, ...]
    quote_asset: str = "USDT"

    def position(self, symbol: str) -> Optional[BrokerPosition]:
        return self.positions.get(symbol)

    def live_positions(self) -> dict:
        """Only the non-flat positions."""
        return {s: p for s, p in self.positions.items() if not p.is_flat}

    def open_orders_for(self, symbol: str) -> tuple:
        return tuple(o for o in self.open_orders if o.symbol == symbol and o.is_open)

    @classmethod
    def empty(cls, equity: float = 0.0, quote_asset: str = "USDT") -> "AccountSnapshot":
        return cls(
            ts=datetime.now(timezone.utc),
            total_wallet_balance=equity, available_balance=equity, equity=equity,
            positions={}, open_orders=(), quote_asset=quote_asset,
        )


# ── broker error model ───────────────────────────────────────────────────────
class BrokerError(Exception):
    """Base for every broker failure.  Carries the venue error ``code`` so
    callers can branch (e.g. distinguish 'insufficient margin' from a bad nonce)."""
    def __init__(self, message: str, *, code: int | str | None = None,
                 retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class TransientBrokerError(BrokerError):
    """A *retryable* failure: network timeout, 5xx, rate limit, stale timestamp.
    The same idempotent request may be safely retried with backoff."""
    def __init__(self, message: str, *, code: int | str | None = None):
        super().__init__(message, code=code, retryable=True)


class AuthError(BrokerError):
    """Authentication / permission failure (bad key, missing trade permission,
    IP not whitelisted).  NOT retryable — operator must fix credentials."""


class OrderRejected(BrokerError):
    """The exchange rejected an order on its merits (insufficient margin, filter
    violation, reduce-only would increase position, immediate-trigger).  NOT
    retryable: re-sending the identical request will fail identically."""


__all__ = [
    "OrderSide", "OrderType", "TimeInForce", "WorkingType", "OrderStatus",
    "OrderRole", "SymbolFilters", "OrderRequest", "OrderReport",
    "BrokerPosition", "Balance", "AccountSnapshot",
    "BrokerError", "TransientBrokerError", "AuthError", "OrderRejected",
]
