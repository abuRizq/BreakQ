"""Cash/position accounting with signed-quantity cash flows.

Opening a position moves cash by -sign*qty*price (so shorts credit cash),
closing moves it by +sign*qty*price; equity = cash + sum(sign*qty*price).
This makes long and short PnL emerge from one set of books.
"""
from __future__ import annotations

import logging

from breakq.domain.models import ExitFill, Position, Trade, dir_sign

log = logging.getLogger(__name__)

_EPS = 1e-12


class Portfolio:
    def __init__(self, cash: float, tf_seconds: int | None = None):
        self.cash = float(cash)
        self.tf_seconds = tf_seconds
        self.positions: dict[str, Position] = {}
        self.trades: list[Trade] = []
        self._total_withdrawn: float = 0.0
        self._withdrawals: list[dict] = []

    @property
    def total_withdrawn(self) -> float:
        return self._total_withdrawn

    @property
    def withdrawals(self) -> list[dict]:
        return list(self._withdrawals)

    def equity(self, prices: dict[str, float] | None = None) -> float:
        prices = prices or {}
        total = self.cash
        for sym, pos in self.positions.items():
            price = prices.get(sym, pos.entry_price)
            total += pos.sign * pos.qty * price
        return total

    def withdraw(self, amount: float, ts=None) -> float:
        """Physically deduct cash from the portfolio (a real withdrawal).

        Deducts *amount* from ``self.cash``, records the event, and returns
        the amount actually withdrawn (capped at available cash so the
        portfolio never goes negative from a withdrawal).
        """
        amount = min(amount, self.cash)
        if amount <= 0:
            return 0.0
        self.cash -= amount
        self._total_withdrawn += amount
        self._withdrawals.append({
            "ts": ts,
            "amount": amount,
            "cumulative": self._total_withdrawn,
            "cash_after": self.cash,
        })
        log.debug(
            "portfolio: withdrew %.2f (cash now %.2f, total withdrawn %.2f)",
            amount, self.cash, self._total_withdrawn,
        )
        return amount

    def open_position(
        self, *, symbol: str, direction: str, qty: float, fill_price: float,
        ts, stop: float, targets, atr: float, strategy: str, score: float, fee: float,
    ) -> Position:
        if symbol in self.positions:
            raise ValueError(f"position already open for {symbol}")
        if qty <= 0:
            raise ValueError("qty must be positive")
        s = dir_sign(direction)
        self.cash -= s * qty * fill_price
        self.cash -= fee
        pos = Position(
            symbol=symbol, direction=direction, qty=qty,
            entry_price=fill_price, entry_ts=ts, stop=stop,
            targets=list(targets), atr=atr, strategy=strategy, score=score,
            initial_qty=qty, initial_stop=stop,
            high_water=fill_price, fees_paid=fee,
        )
        self.positions[symbol] = pos
        return pos

    def restore_position(self, pos: Position) -> None:
        self.positions[pos.symbol] = pos

    def close_partial(self, pos: Position, qty: float, price: float,
                      fee: float, ts, reason: str, impact_bps: float = 0.0) -> Trade | None:
        """Close part (or all) of a position. Returns the completed Trade
        when the position is fully closed, else None."""
        qty = min(qty, pos.qty)
        if qty <= 0:
            return None
        s = pos.sign
        self.cash += s * qty * price
        self.cash -= fee
        pos.realized_gross += s * qty * (price - pos.entry_price)
        pos.fees_paid += fee
        pos.qty -= qty
        pos.exits.append(ExitFill(ts=ts, price=price, qty=qty, reason=reason,
                                  impact_bps=float(impact_bps)))
        if pos.qty > _EPS:
            return None

        exit_qty = sum(f.qty for f in pos.exits)
        avg_exit = sum(f.price * f.qty for f in pos.exits) / exit_qty
        pnl = pos.realized_gross - pos.fees_paid
        risk = pos.initial_qty * pos.risk_per_unit
        bars_held = None
        if self.tf_seconds:
            try:
                bars_held = round((ts - pos.entry_ts).total_seconds() / self.tf_seconds, 2)
            except (TypeError, AttributeError):
                bars_held = None
        trade = Trade(
            symbol=pos.symbol, strategy=pos.strategy, direction=pos.direction,
            entry_ts=pos.entry_ts, exit_ts=ts,
            entry_price=pos.entry_price, exit_price=avg_exit,
            qty=pos.initial_qty, pnl=pnl, fees=pos.fees_paid,
            r_multiple=pnl / risk if risk > 0 else 0.0,
            reason=reason, bars_held=bars_held, score=pos.score,
        )
        self.positions.pop(pos.symbol, None)
        self.trades.append(trade)
        return trade
