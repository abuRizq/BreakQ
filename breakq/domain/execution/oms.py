"""Order & Execution Management System — the pure planning brain of live trading.

This module turns a strategy :class:`~breakq.domain.models.Signal` into a concrete
set of broker :class:`~breakq.domain.execution.orders.OrderRequest`s, and diffs the
engine's intent against the exchange's reported truth.  It is **pure** (no IO, no
broker, no clock): it takes data in, returns plans out, and is exhaustively unit
testable.  The LiveTrader (application layer) owns the side-effects of actually
sending what the planner returns.

Two responsibilities:

1. **Bracket planning** — every entry is paired with a *server-side* protective
   stop (``STOP_MARKET closePosition``) so the position can never be left naked if
   the bot process dies.  Take-profits (an optional partial TP1 + a final TP) and
   a chandelier trail-tightening of the stop mirror the validated backtest's
   exit structure, but the baseline stop always lives on the exchange.

2. **Reconciliation** — compare the live :class:`AccountSnapshot` to the set of
   symbols the engine believes it manages, and classify every divergence:
   positions that lost their protective stop (re-arm!), positions that closed on
   the venue (finalize + cancel siblings — there is no native OCO on futures),
   and positions the engine does not know about (orphans → alert, never silently
   trade around them).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from breakq.domain.models import Signal, dir_sign
from breakq.domain.risk import position_size
from breakq.domain.execution.orders import (
    AccountSnapshot, BrokerPosition, OrderRequest, OrderReport, OrderRole,
    OrderSide, OrderType, SymbolFilters, WorkingType,
)

# Binance newClientOrderId charset/length: ^[\.A-Za-z0-9_-]{1,36}$ .  We stay
# well inside it: "bq-" + 12 id chars + role letter + up to 4 seq digits.
_ID_SAFE = re.compile(r"[^A-Za-z0-9]")
_ROLE_LETTER = {OrderRole.ENTRY: "E", OrderRole.STOP: "S",
                OrderRole.TAKE_PROFIT: "T", OrderRole.FLATTEN: "X"}


def client_order_id(signal_id: str, role: OrderRole, seq: int = 0,
                    prefix: str = "bq") -> str:
    """Deterministic, venue-safe idempotency key for an order.

    Derived from the signal id so a crash-then-retry of the *same* logical order
    reuses the *same* id (the exchange dedups it).  ``seq`` distinguishes
    successive protective-stop replacements during a trail (each is a new order).
    """
    short = _ID_SAFE.sub("", signal_id or "")[:12] or "anon"
    suffix = f"{_ROLE_LETTER[role]}{seq}" if seq else _ROLE_LETTER[role]
    return f"{prefix}-{short}-{suffix}"[:36]


@dataclass(frozen=True)
class EntryPlan:
    """The intent to OPEN a position: the entry order plus the protective levels
    to arm once it fills.  ``qty`` is the intended size (the actual fill may be
    smaller — protection is always sized to the *real* fill)."""
    signal_id: str
    symbol: str
    direction: str
    entry: OrderRequest
    qty: float
    stop_price: float
    targets: tuple
    notional: float

    @property
    def exit_side(self) -> OrderSide:
        return OrderSide.for_exit(self.direction)


class OrderPlanner:
    """Builds entry brackets and trail updates from signals + exchange filters.

    Stateless; one instance can plan for the whole universe.  All sizing reuses
    the SAME ``risk.position_size`` the backtest uses, so live and simulated
    sizing are identical given the same equity/levels.
    """

    def __init__(self, risk_cfg, exec_cfg, *, leverage: float = 1.0,
                 margin_buffer: float = 0.98, id_prefix: str = "bq",
                 working_type: WorkingType = WorkingType.MARK_PRICE):
        self.risk = risk_cfg
        self.exec = exec_cfg
        self.leverage = float(leverage) if leverage and leverage > 0 else 1.0
        self.margin_buffer = float(margin_buffer)
        self.id_prefix = id_prefix
        self.working_type = working_type

    # ── entry ────────────────────────────────────────────────────────────────
    def plan_entry(self, sig: Signal, filters: SymbolFilters, equity: float,
                   *, available_margin: float | None = None,
                   scale: float = 1.0) -> EntryPlan | None:
        """Size and build the MARKET entry order for *sig*, or return None when
        the position cannot be sized to a tradeable quantity.

        *available_margin* (futures) caps qty so the order's initial margin
        (notional/leverage) fits free collateral, with a small buffer for fees.
        *scale* is the loss-guard throttle's de-risking multiplier.
        """
        entry_ref = float(sig.entry)
        if not (math.isfinite(entry_ref) and entry_ref > 0):
            return None
        qty = position_size(equity, sig.entry, sig.stop, self.risk, scale)
        if qty <= 0:
            return None

        # Futures margin cap: notional/leverage must fit available collateral.
        if available_margin is not None and available_margin > 0:
            max_qty = self.margin_buffer * available_margin * self.leverage / entry_ref
            qty = min(qty, max_qty)

        qty = filters.round_qty(qty)
        if not filters.is_tradeable(qty, entry_ref):
            return None

        entry = OrderRequest(
            symbol=sig.symbol,
            side=OrderSide.for_entry(sig.direction),
            type=OrderType.MARKET,
            quantity=qty,
            reduce_only=False,
            role=OrderRole.ENTRY,
            client_order_id=client_order_id(sig.signal_id, OrderRole.ENTRY,
                                            prefix=self.id_prefix),
            signal_id=sig.signal_id,
        )
        return EntryPlan(
            signal_id=sig.signal_id, symbol=sig.symbol, direction=sig.direction,
            entry=entry, qty=qty, stop_price=float(sig.stop),
            targets=tuple(float(t) for t in sig.targets),
            notional=qty * entry_ref,
        )

    # ── protective bracket (placed AFTER the entry fills, sized to real fill) ──
    def plan_protection(self, plan: EntryPlan, filled_qty: float,
                        filters: SymbolFilters) -> list[OrderRequest]:
        """Build the resting protective orders for a filled entry: a server-side
        STOP_MARKET that closes the WHOLE position, plus an optional partial TP1
        (reduce-only) and a final take-profit (closePosition).

        The stop and final TP use ``closePosition`` so they always cover whatever
        remains — even after the partial TP1 fills — which removes the qty-drift
        class of bugs entirely.  Sized to *filled_qty* so a partial entry fill is
        protected for exactly what we hold.
        """
        if filled_qty <= 0:
            return []
        exit_side = plan.exit_side
        out: list[OrderRequest] = []

        # (1) protective stop — always on the exchange, closes the whole position.
        stop_px = filters.round_stop_price(plan.stop_price, exit_side)
        out.append(OrderRequest(
            symbol=plan.symbol, side=exit_side, type=OrderType.STOP_MARKET,
            stop_price=stop_px, close_position=True, working_type=self.working_type,
            role=OrderRole.STOP,
            client_order_id=client_order_id(plan.signal_id, OrderRole.STOP,
                                            prefix=self.id_prefix),
            signal_id=plan.signal_id,
        ))

        targets = plan.targets
        if not targets:
            return out

        # (2) optional partial TP1 (reduce-only) — only if BOTH the scaled-out qty
        #     AND the surviving remainder are independently tradeable.
        tp1_frac = float(self.exec.tp1_fraction)
        if len(targets) >= 2 and 0.0 < tp1_frac < 1.0:
            tp1_qty = filters.round_qty(filled_qty * tp1_frac)
            remainder = filters.round_qty(filled_qty - tp1_qty)
            tp1_px = filters.round_price(targets[0])
            if (filters.is_tradeable(tp1_qty, tp1_px)
                    and filters.is_tradeable(remainder, tp1_px)):
                out.append(OrderRequest(
                    symbol=plan.symbol, side=exit_side,
                    type=OrderType.TAKE_PROFIT_MARKET, quantity=tp1_qty,
                    stop_price=tp1_px, reduce_only=True,
                    working_type=self.working_type, role=OrderRole.TAKE_PROFIT,
                    client_order_id=client_order_id(plan.signal_id,
                                                    OrderRole.TAKE_PROFIT, seq=1,
                                                    prefix=self.id_prefix),
                    signal_id=plan.signal_id,
                ))

        # (3) final take-profit — closePosition at the last target.
        if self.exec.exit_at_final_target:
            final_px = filters.round_price(targets[-1])
            out.append(OrderRequest(
                symbol=plan.symbol, side=exit_side,
                type=OrderType.TAKE_PROFIT_MARKET, close_position=True,
                stop_price=final_px, working_type=self.working_type,
                role=OrderRole.TAKE_PROFIT,
                client_order_id=client_order_id(plan.signal_id,
                                                OrderRole.TAKE_PROFIT, seq=9,
                                                prefix=self.id_prefix),
                signal_id=plan.signal_id,
            ))
        return out

    # ── chandelier trail (tighten the server-side stop, never loosen) ──────────
    def trail_stop_price(self, direction: str, high_water: float, atr: float,
                         current_stop: float, filters: SymbolFilters) -> float | None:
        """Chandelier stop = best price in favour minus ``trail_atr_mult*ATR``.
        Returns a NEW, tighter, tick-rounded stop price (to replace the resting
        stop), or None when the trail would not improve the current stop.

        Mirrors ``ExecutionSimulator.manage_bar`` step 4, but as a price to push
        to the exchange rather than an in-memory mutation."""
        if not (math.isfinite(atr) and atr > 0):
            return None
        s = dir_sign(direction)
        trail = high_water - s * float(self.exec.trail_atr_mult) * atr
        new_stop = max(current_stop, trail) if s == 1 else min(current_stop, trail)
        exit_side = OrderSide.for_exit(direction)
        rounded = filters.round_stop_price(new_stop, exit_side)
        # Only act when strictly tighter than the live stop (avoid churn).
        tighter = (rounded > current_stop) if s == 1 else (rounded < current_stop)
        return rounded if tighter else None

    def stop_replacement(self, signal_id: str, symbol: str, direction: str,
                         new_stop_price: float, seq: int) -> OrderRequest:
        """A fresh STOP_MARKET closePosition order at *new_stop_price* (used after
        cancelling the prior stop during a trail).  ``seq`` keeps the client id
        unique across replacements."""
        return OrderRequest(
            symbol=symbol, side=OrderSide.for_exit(direction),
            type=OrderType.STOP_MARKET, stop_price=new_stop_price,
            close_position=True, working_type=self.working_type, role=OrderRole.STOP,
            client_order_id=client_order_id(signal_id, OrderRole.STOP, seq=seq,
                                            prefix=self.id_prefix),
            signal_id=signal_id,
        )

    # ── flatten (emergency / loss-guard) ──────────────────────────────────────
    def plan_flatten(self, position: BrokerPosition, filters: SymbolFilters,
                     signal_id: str = "flat", seq: int = 0) -> OrderRequest:
        """A reduce-only MARKET order that closes *position* immediately (taker).
        Used by the kill-switch, the loss-guard flatten and `breakq flatten`."""
        exit_side = OrderSide.for_exit(position.direction)
        qty = filters.round_qty(abs(position.qty))
        return OrderRequest(
            symbol=position.symbol, side=exit_side, type=OrderType.MARKET,
            quantity=qty, reduce_only=True, role=OrderRole.FLATTEN,
            client_order_id=client_order_id(signal_id, OrderRole.FLATTEN, seq=seq,
                                            prefix=self.id_prefix),
            signal_id=signal_id,
        )

    # ── partial close (hedging by-price TP1) ──────────────────────────────────
    def plan_partial_close(self, position: BrokerPosition, filters: SymbolFilters,
                           qty: float, signal_id: str = "tp1",
                           seq: int = 8) -> OrderRequest:
        """A reduce-only MARKET order that closes *qty* of *position* (taker).

        The by-price TP1 scale-out for HEDGING venues, where a resting
        reduce-only limit would open an opposite hedge leg instead of scaling
        out (a netting venue rests the TP1 limit and never needs this).  The
        role stays TAKE_PROFIT (it *is* the TP1 fill, paid taker instead of
        maker); ``seq`` defaults to 8 because the bracket already reserves
        TAKE_PROFIT seq 1 (the resting TP1) and seq 9 (the final TP) — a
        collision would hit the venue's idempotency and return the resting
        order instead of executing the close."""
        exit_side = OrderSide.for_exit(position.direction)
        q = filters.round_qty(min(abs(qty), abs(position.qty)))
        return OrderRequest(
            symbol=position.symbol, side=exit_side, type=OrderType.MARKET,
            quantity=q, reduce_only=True, role=OrderRole.TAKE_PROFIT,
            client_order_id=client_order_id(signal_id, OrderRole.TAKE_PROFIT,
                                            seq=seq, prefix=self.id_prefix),
            signal_id=signal_id,
        )


# ── reconciliation ───────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ReconcileReport:
    """The classified diff between engine intent (``managed`` symbols) and the
    exchange's reported truth (``snapshot``).  Each list names symbols the
    LiveTrader must act on this cycle."""
    protective_gaps: tuple = ()    # live positions with NO resting protective stop
    closed: tuple = ()             # managed symbols now flat on the venue (exit hit)
    orphans: tuple = ()            # live positions the engine does not manage
    stale_orders: tuple = ()       # symbols flat on the venue but with resting orders

    @property
    def clean(self) -> bool:
        return not (self.protective_gaps or self.closed or self.orphans
                    or self.stale_orders)

    def to_dict(self) -> dict:
        return {
            "protective_gaps": list(self.protective_gaps),
            "closed": list(self.closed),
            "orphans": list(self.orphans),
            "stale_orders": list(self.stale_orders),
        }


def _has_live_stop(orders: tuple, exit_side: OrderSide) -> bool:
    """True if there is a resting STOP_MARKET on the position's exit side."""
    return any(
        o.type is OrderType.STOP_MARKET and o.side is exit_side and o.is_open
        for o in orders
    )


class Reconciler:
    """Diffs an :class:`AccountSnapshot` against the engine's managed-symbol set.

    Pure: hand it the snapshot + the symbols the engine thinks it holds; it
    returns the classified divergences.  The trader decides the response (re-arm,
    finalize, alert) but the *detection* logic — especially the naked-position
    check, the most important safety guarantee in live trading — is centralized
    and tested here.
    """

    def reconcile(self, snapshot: AccountSnapshot,
                  managed_symbols: set[str]) -> ReconcileReport:
        live = snapshot.live_positions()
        live_symbols = set(live.keys())

        protective_gaps: list[str] = []
        orphans: list[str] = []
        for sym, pos in live.items():
            exit_side = OrderSide.for_exit(pos.direction)
            if not _has_live_stop(snapshot.open_orders_for(sym), exit_side):
                protective_gaps.append(sym)
            if sym not in managed_symbols:
                orphans.append(sym)

        # Managed symbols that are flat on the venue => an exit (stop/TP) filled
        # or the position was closed manually: finalize and clean up siblings.
        closed = [s for s in managed_symbols if s not in live_symbols]

        # Resting orders for a symbol that is flat => OCO leftovers to cancel.
        stale = sorted({o.symbol for o in snapshot.open_orders
                        if o.symbol not in live_symbols})

        return ReconcileReport(
            protective_gaps=tuple(sorted(protective_gaps)),
            closed=tuple(sorted(closed)),
            orphans=tuple(sorted(orphans)),
            stale_orders=tuple(stale),
        )


__all__ = [
    "client_order_id", "EntryPlan", "OrderPlanner",
    "ReconcileReport", "Reconciler",
]
