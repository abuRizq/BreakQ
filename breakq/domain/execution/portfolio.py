"""Cash/position accounting — two equivalent book-keeping conventions.

**Spot (legacy, default).**  Opening a position moves cash by ``-sign*qty*price``
(so shorts credit cash), closing moves it by ``+sign*qty*price``; equity =
``cash + sum(sign*qty*price)``.  This makes long and short PnL emerge from one
set of books, but it has no margin concept: a long is implicitly cash-funded
while a short mints cash and is unconstrained (an inconsistent spot/futures
hybrid — see the engine docs).

**Futures / margin (``futures.enabled``).**  ``cash`` is the realized *wallet
balance* (collateral).  Opening a position reserves **initial margin =
notional / leverage** but does NOT spend the notional — only the entry fee
leaves the wallet.  Closing realizes PnL only (``+sign*qty*(price-entry) -
fee``).  Equity = ``wallet + sum(sign*qty*(mark-entry))`` (wallet + unrealized
PnL).  Both legs consume margin symmetrically, so a short can no longer create
free leverage.  Periodic funding and forced liquidation are applied by the
:class:`~breakq.domain.execution.simulator.ExecutionSimulator`.

Both conventions yield the *same* equity number (``initial - fees +/- funding +
unrealized``); they differ only in how ``cash`` is defined and in the margin
constraints the simulator enforces on top.
"""
from __future__ import annotations

import logging

from breakq.domain.models import ExitFill, Position, Trade, dir_sign

log = logging.getLogger(__name__)

_EPS = 1e-12


class Portfolio:
    def __init__(self, cash: float, tf_seconds: int | None = None, futures=None):
        self.cash = float(cash)
        self.tf_seconds = tf_seconds
        # Futures/margin mode: ``futures`` is a FuturesConfig (or None).  When
        # enabled, cash is the wallet balance and entries reserve margin instead
        # of spending notional.
        self.futures = futures
        self._futures = futures is not None and futures.enabled
        if self._futures:
            lev = float(futures.leverage)
            self._leverage = lev if lev > 0 else 1.0
            self._mmr = float(futures.maintenance_margin_rate)
        self.positions: dict[str, Position] = {}
        self.trades: list[Trade] = []
        self._total_withdrawn: float = 0.0
        self._withdrawals: list[dict] = []

    # ── margin accounting (futures mode) ─────────────────────────────────────
    def position_margin(self, pos: Position) -> float:
        """Live initial margin a position currently ties up = qty*entry/leverage.
        Recomputed from current qty so a scale-out releases margin.  0 in spot
        mode (no margin concept)."""
        if not self._futures:
            return 0.0
        return pos.qty * pos.entry_price / (pos.leverage or 1.0)

    def used_margin(self) -> float:
        """Total initial margin reserved across all open positions (cross margin)."""
        if not self._futures:
            return 0.0
        return sum(self.position_margin(p) for p in self.positions.values())

    def available_margin(self, equity: float) -> float:
        """Free collateral for new positions (cross margin) = equity - used margin.
        In spot mode falls back to ``cash`` (the legacy long-affordability basis)."""
        if not self._futures:
            return self.cash
        return equity - self.used_margin()

    @property
    def total_withdrawn(self) -> float:
        return self._total_withdrawn

    @property
    def withdrawals(self) -> list[dict]:
        return list(self._withdrawals)

    def equity(self, prices: dict[str, float] | None = None) -> float:
        prices = prices or {}
        total = self.cash
        if self._futures:
            # wallet + unrealized PnL (cash already excludes the notional)
            for sym, pos in self.positions.items():
                price = prices.get(sym, pos.entry_price)
                total += pos.sign * pos.qty * (price - pos.entry_price)
            return total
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
        if self._futures:
            # Margin reservation: the notional is NOT spent — only the fee
            # leaves the wallet.  Both legs are treated identically (symmetric).
            self.cash -= fee
        else:
            # Legacy spot: cash flows by the full notional (shorts credit cash).
            self.cash -= s * qty * fill_price
            self.cash -= fee
        pos = Position(
            symbol=symbol, direction=direction, qty=qty,
            entry_price=fill_price, entry_ts=ts, stop=stop,
            targets=list(targets), atr=atr, strategy=strategy, score=score,
            initial_qty=qty, initial_stop=stop,
            high_water=fill_price, fees_paid=fee,
        )
        if self._futures:
            pos.leverage = self._leverage
            pos.initial_margin = self.position_margin(pos)
            pos.liq_price = self._liquidation_price(s, fill_price, self._leverage, self._mmr)
            pos.last_funding_ts = ts
        self.positions[symbol] = pos
        return pos

    @staticmethod
    def _liquidation_price(sign: int, entry: float, leverage: float, mmr: float) -> float:
        """Isolated-margin liquidation price: the mark level at which the
        position's margin + unrealized PnL no longer covers maintenance margin.

            long  : entry * (1 - 1/lev) / (1 - mmr)
            short : entry * (1 + 1/lev) / (1 + mmr)
        """
        if sign == 1:
            denom = 1.0 - mmr
            return entry * (1.0 - 1.0 / leverage) / denom if denom > 0 else 0.0
        denom = 1.0 + mmr
        return entry * (1.0 + 1.0 / leverage) / denom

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
        if self._futures:
            # Realize PnL only; the reserved margin is released implicitly as
            # qty drops (used_margin is recomputed live).  Funding already left
            # the wallet as it accrued (see ExecutionSimulator.accrue_funding).
            self.cash += s * qty * (price - pos.entry_price)
        else:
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
        # Net PnL is realized price PnL minus fees minus cumulative funding
        # (funding already debited the wallet during the hold, so it is part of
        # the trade's economic result and keeps final_equity = initial + Σ pnl).
        funding = pos.funding_paid if self._futures else 0.0
        pnl = pos.realized_gross - pos.fees_paid - funding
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
            funding=funding,
        )
        self.positions.pop(pos.symbol, None)
        self.trades.append(trade)
        return trade
