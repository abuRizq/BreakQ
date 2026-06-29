"""A deterministic, in-memory USD-M perpetual-futures exchange.

This is NOT a mock — it is a faithful, self-contained simulation of the subset of
Binance USD-M semantics the engine uses, with real cross-margin wallet
accounting, taker fees, lot-size / tick-size / min-notional validation, and
server-side resting STOP_MARKET / TAKE_PROFIT_MARKET / reduce-only / closePosition
orders that trigger off a mark price.  Two jobs:

  * **Dry-run**: the live trader routes real signals through this broker, seeded
    from real market marks, so an operator can watch exactly what orders *would*
    be sent (and how the bracket behaves) without risking a cent.
  * **Tests**: the whole live path — bracket placement, a stop firing, OCO
    cleanup, reconciliation, the kill-switch flatten — is exercised end-to-end
    deterministically, with no network.

Drive it from a test/dry-run loop by calling :meth:`mark` to set each symbol's
price; that is the simulated clock that triggers resting orders.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from breakq.domain.ports import Broker
from breakq.domain.execution.portfolio import Portfolio
from breakq.domain.execution.orders import (
    AccountSnapshot, BrokerPosition, OrderRejected, OrderReport, OrderRequest,
    OrderSide, OrderStatus, OrderType, SymbolFilters,
)


def _D(v) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v))


@dataclass
class _Pos:
    """An open position: signed qty (+long/-short) and weighted entry price."""
    symbol: str
    qty: float = 0.0
    entry_price: float = 0.0

    @property
    def is_flat(self) -> bool:
        return abs(self.qty) < 1e-12


@dataclass
class _Resting:
    """A resting (open) order with the exchange-assigned id and fill state."""
    req: OrderRequest
    exchange_order_id: str
    status: OrderStatus = OrderStatus.NEW
    executed_qty: float = 0.0
    avg_price: float = 0.0
    created_ms: int = 0


class FakeBroker(Broker):
    name = "fake"
    is_live = False

    def __init__(self, balance: float = 10_000.0, *, fee_rate: float = 0.0004,
                 leverage: int = 1, quote_asset: str = "USDT",
                 default_filters: SymbolFilters | None = None,
                 filters: dict | None = None, clock=None):
        self._wallet = float(balance)
        self._fee_rate = float(fee_rate)
        self._default_leverage = int(leverage) if leverage > 0 else 1
        self._quote = quote_asset
        self._default_filters = default_filters or SymbolFilters(
            symbol="*", tick_size="0.01", step_size="0.001",
            min_qty="0.001", min_notional="5",
        )
        self._filters: dict[str, SymbolFilters] = dict(filters or {})
        self._clock = clock or (lambda: int(time.time() * 1000))

        self._positions: dict[str, _Pos] = {}
        self._open: dict[str, _Resting] = {}     # client_order_id -> resting order
        self._history: dict[str, OrderReport] = {}  # client_order_id -> terminal report
        self._marks: dict[str, float] = {}
        self._leverage: dict[str, int] = {}
        self._oid = 0
        # observability for dry-run / tests: realized PnL & fees booked so far.
        self.realized_pnl = 0.0
        self.fees_paid = 0.0

    # ── Broker port ──────────────────────────────────────────────────────────
    def server_time_ms(self) -> int:
        return int(self._clock())

    def exchange_filters(self, symbol: str) -> SymbolFilters:
        f = self._filters.get(symbol)
        if f is None:
            f = SymbolFilters(
                symbol=symbol, tick_size=self._default_filters.tick_size,
                step_size=self._default_filters.step_size,
                min_qty=self._default_filters.min_qty,
                max_qty=self._default_filters.max_qty,
                min_notional=self._default_filters.min_notional,
            )
            self._filters[symbol] = f
        return f

    def set_leverage(self, symbol: str, leverage: int) -> None:
        self._leverage[symbol] = int(leverage) if leverage > 0 else 1

    def account_snapshot(self) -> AccountSnapshot:
        positions: dict[str, BrokerPosition] = {}
        upnl_total = 0.0
        used_margin = 0.0
        for sym, p in self._positions.items():
            mark = self._marks.get(sym, p.entry_price)
            upnl = p.qty * (mark - p.entry_price)  # signed qty handles direction
            upnl_total += upnl
            lev = self._leverage.get(sym, self._default_leverage)
            used_margin += abs(p.qty) * p.entry_price / lev
            positions[sym] = BrokerPosition(
                symbol=sym, qty=p.qty, entry_price=p.entry_price, mark_price=mark,
                leverage=lev, unrealized_pnl=upnl,
                liquidation_price=self._liq_price(p, lev),
            )
        equity = self._wallet + upnl_total
        available = equity - used_margin
        return AccountSnapshot(
            ts=datetime.now(timezone.utc),
            total_wallet_balance=self._wallet,
            available_balance=max(available, 0.0),
            equity=equity,
            positions=positions,
            open_orders=tuple(self._report(r) for r in self._open.values()),
            quote_asset=self._quote,
        )

    def open_orders(self, symbol: str | None = None) -> list[OrderReport]:
        return [self._report(r) for r in self._open.values()
                if symbol is None or r.req.symbol == symbol]

    def place_order(self, req: OrderRequest) -> OrderReport:
        # Idempotency: a re-send of the same client id never double-acts.
        if req.client_order_id in self._open:
            return self._report(self._open[req.client_order_id])
        if req.client_order_id in self._history:
            return self._history[req.client_order_id]

        self._validate(req)
        self._oid += 1
        eoid = str(self._oid)
        resting = _Resting(req=req, exchange_order_id=eoid,
                           created_ms=self.server_time_ms())

        if req.type is OrderType.MARKET:
            mark = self._require_mark(req.symbol)
            self._execute_fill(resting, mark)
            report = self._report(resting)
            self._history[req.client_order_id] = report
            return report

        # LIMIT / STOP_MARKET / TAKE_PROFIT_MARKET rest until triggered.
        self._open[req.client_order_id] = resting
        return self._report(resting)

    def cancel_order(self, symbol: str, client_order_id: str) -> OrderReport:
        resting = self._open.pop(client_order_id, None)
        if resting is None:
            # Already gone (filled/canceled): not an error — return what we know.
            if client_order_id in self._history:
                return self._history[client_order_id]
            raise OrderRejected(f"unknown order {client_order_id}", code=-2011)
        resting.status = OrderStatus.CANCELED
        report = self._report(resting)
        self._history[client_order_id] = report
        return report

    def cancel_all(self, symbol: str) -> None:
        for cid in [c for c, r in self._open.items() if r.req.symbol == symbol]:
            self.cancel_order(symbol, cid)

    # ── simulation clock: set a mark and trigger resting orders ───────────────
    def mark(self, symbol: str, price: float) -> list[OrderReport]:
        """Advance the simulated price for *symbol*; fill any resting order whose
        trigger the move crosses.  Returns the orders that filled this tick."""
        self._marks[symbol] = float(price)
        filled: list[OrderReport] = []
        # Snapshot ids first: filling a closePosition order may flatten others.
        for cid in [c for c, r in self._open.items() if r.req.symbol == symbol]:
            resting = self._open.get(cid)
            if resting is None:
                continue
            if self._triggered(resting, float(price)):
                self._execute_fill(resting, self._trigger_price(resting, float(price)))
                self._open.pop(cid, None)
                report = self._report(resting)
                self._history[cid] = report
                filled.append(report)
        return filled

    def settle_marks(self, prices: dict) -> list[OrderReport]:
        """Apply a batch of ``{symbol: mark}`` prices, returning every fill they
        trigger (the Broker-port hook the live trader calls each cycle)."""
        filled: list[OrderReport] = []
        for sym, px in prices.items():
            filled.extend(self.mark(sym, px))
        return filled

    def set_mark(self, symbol: str, price: float) -> None:
        """Set a mark WITHOUT triggering (used to seed prices before placing)."""
        self._marks[symbol] = float(price)

    # ── internals ─────────────────────────────────────────────────────────────
    def _require_mark(self, symbol: str) -> float:
        mark = self._marks.get(symbol)
        if mark is None or mark <= 0:
            raise OrderRejected(f"no mark price for {symbol}", code=-4131)
        return mark

    def _validate(self, req: OrderRequest) -> None:
        f = self.exchange_filters(req.symbol)
        step, tick = f.step_size, f.tick_size
        if not req.close_position:
            if _D(req.quantity) <= 0:
                raise OrderRejected("qty must be > 0", code=-1100)
            if step > 0 and (_D(req.quantity) % step) != 0:
                raise OrderRejected(
                    f"qty {req.quantity} not a multiple of step {step}", code=-1111)
            if not f.meets_min_qty(req.quantity):
                raise OrderRejected(
                    f"qty {req.quantity} < minQty {f.min_qty}", code=-1013)
        for px in (req.price, req.stop_price):
            if px is not None and tick > 0 and (_D(px) % tick) != 0:
                raise OrderRejected(
                    f"price {px} not a multiple of tick {tick}", code=-1111)
        # reduce-only / closePosition with no position would do nothing useful;
        # mirror Binance's -2022 rejection for a reduce-only that can't reduce.
        if (req.reduce_only and req.type is OrderType.MARKET):
            pos = self._positions.get(req.symbol)
            if pos is None or pos.is_flat:
                raise OrderRejected("reduce-only order with no position", code=-2022)
        # "would immediately trigger" guard for stops/TPs (-2021).
        if req.stop_price is not None and req.symbol in self._marks:
            self._guard_immediate_trigger(req)

    def _guard_immediate_trigger(self, req: OrderRequest) -> None:
        mark = self._marks[req.symbol]
        sp = req.stop_price
        bad = False
        if req.type is OrderType.STOP_MARKET:
            # SELL stop must sit BELOW mark; BUY stop ABOVE mark.
            bad = (req.side is OrderSide.SELL and sp >= mark) or \
                  (req.side is OrderSide.BUY and sp <= mark)
        elif req.type is OrderType.TAKE_PROFIT_MARKET:
            # SELL TP must sit ABOVE mark; BUY TP BELOW mark.
            bad = (req.side is OrderSide.SELL and sp <= mark) or \
                  (req.side is OrderSide.BUY and sp >= mark)
        if bad:
            raise OrderRejected(
                f"order would immediately trigger (stop {sp} vs mark {mark})",
                code=-2021)

    def _triggered(self, r: _Resting, mark: float) -> bool:
        req = r.req
        sp = req.stop_price
        if req.type is OrderType.STOP_MARKET:
            return (req.side is OrderSide.SELL and mark <= sp) or \
                   (req.side is OrderSide.BUY and mark >= sp)
        if req.type is OrderType.TAKE_PROFIT_MARKET:
            return (req.side is OrderSide.SELL and mark >= sp) or \
                   (req.side is OrderSide.BUY and mark <= sp)
        if req.type is OrderType.LIMIT:
            return (req.side is OrderSide.BUY and mark <= req.price) or \
                   (req.side is OrderSide.SELL and mark >= req.price)
        return False

    @staticmethod
    def _trigger_price(r: _Resting, mark: float) -> float:
        # Stops/TPs fill at the trigger (a gap past it would fill worse on a real
        # venue; the conservative trigger price keeps the fake deterministic).
        if r.req.type is OrderType.LIMIT:
            return r.req.price
        return r.req.stop_price if r.req.stop_price is not None else mark

    def _execute_fill(self, r: _Resting, price: float) -> None:
        """Apply a fill to the wallet + position book and mark the order FILLED."""
        req = r.req
        pos = self._positions.setdefault(req.symbol, _Pos(symbol=req.symbol))
        side_sign = 1 if req.side is OrderSide.BUY else -1

        if req.close_position:
            qty = abs(pos.qty)
        elif req.reduce_only:
            qty = min(req.quantity, abs(pos.qty))
        else:
            qty = req.quantity
        if qty <= 0:
            r.status = OrderStatus.CANCELED  # nothing to do (e.g. already flat)
            return

        signed = side_sign * qty
        new_qty = pos.qty + signed
        # Reducing / closing realizes PnL on the closed portion.
        reducing = (pos.qty != 0) and (side_sign != (1 if pos.qty > 0 else -1))
        if reducing:
            close_qty = min(qty, abs(pos.qty))
            realized = (1 if pos.qty > 0 else -1) * close_qty * (price - pos.entry_price)
            self._wallet += realized
            self.realized_pnl += realized
        else:
            # Opening or increasing: weighted-average the entry price.
            if abs(pos.qty) > 1e-12:
                pos.entry_price = (
                    (pos.entry_price * abs(pos.qty) + price * qty) / (abs(pos.qty) + qty)
                )
            else:
                pos.entry_price = price
        pos.qty = new_qty
        if pos.is_flat:
            pos.qty = 0.0
            pos.entry_price = 0.0

        fee = qty * price * self._fee_rate
        self._wallet -= fee
        self.fees_paid += fee

        r.status = OrderStatus.FILLED
        r.executed_qty = qty
        r.avg_price = price

    def _liq_price(self, p: _Pos, lev: int) -> float:
        if p.is_flat or lev <= 0:
            return 0.0
        # Same isolated-margin formula the futures simulator uses, with mmr=0
        # (the dry-run venue folds maintenance margin into leverage).
        sign = 1 if p.qty > 0 else -1
        return Portfolio._liquidation_price(sign, p.entry_price, lev, 0.0)

    def _report(self, r: _Resting) -> OrderReport:
        req = r.req
        return OrderReport(
            symbol=req.symbol, client_order_id=req.client_order_id,
            exchange_order_id=r.exchange_order_id, side=req.side, type=req.type,
            status=r.status, orig_qty=req.quantity, executed_qty=r.executed_qty,
            avg_price=r.avg_price, stop_price=req.stop_price,
            reduce_only=req.reduce_only, close_position=req.close_position,
            role=req.role,
            ts=datetime.fromtimestamp(r.created_ms / 1000, tz=timezone.utc),
            raw={},
        )


__all__ = ["FakeBroker"]
