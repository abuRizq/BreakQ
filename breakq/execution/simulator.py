"""Bar-by-bar execution simulator with conservative fill assumptions.

Fill model, applied in this order on every bar (long shown; short mirrored):
  1. Stop check FIRST (conservative: if a bar touches both the stop and a
     target, the stop is assumed to fill). A gap open beyond the stop fills
     at the open, with adverse slippage.
  2. First target (TP1): partial scale-out at the limit price (or the open
     if the bar gapped beyond it - a favourable gap improves the fill).
     Optionally moves the stop to breakeven.
  3. Final target: takes the remainder off after TP1 has been hit.
  4. Trailing stop: a chandelier stop (extreme close in favour minus
     trail_atr_mult * current ATR) ratchets the stop, never loosening it.

Slippage is applied adversely on market/stop fills; limit-style target
fills are assumed to fill at the limit. Commissions are charged per side.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from ..config import ExecutionConfig, RiskConfig
from ..models import Position, Signal, Trade
from ..risk import position_size
from .portfolio import Portfolio

log = logging.getLogger(__name__)

_MIN_REMAINDER = 1e-9


@dataclass(frozen=True)
class BarView:
    ts: object
    open: float
    high: float
    low: float
    close: float
    volume: float
    atr: float


class ExecutionSimulator:
    def __init__(self, exec_cfg: ExecutionConfig, risk_cfg: RiskConfig):
        self.cfg = exec_cfg
        self.risk = risk_cfg
        self.slip = float(exec_cfg.slippage_bps) / 1e4
        self.fee_rate = float(exec_cfg.commission_bps) / 1e4

    def fee(self, notional: float) -> float:
        return abs(notional) * self.fee_rate

    def open_from_signal(self, portfolio: Portfolio, sig: Signal,
                         ref_price: float, ts, equity: float) -> Position | None:
        """Open a position from a signal at ref_price (next bar's open in a
        backtest) with adverse slippage. Returns None if it cannot be sized."""
        s = sig.sign
        fill = ref_price * (1.0 + s * self.slip)
        if not math.isfinite(fill) or fill <= 0:
            return None
        # a gap can put the open beyond the stop; the setup is void
        if s * (fill - sig.stop) <= 0:
            return None
        qty = position_size(equity, fill, sig.stop, self.risk)
        if s == 1:
            # cash constraint for longs
            affordable = max(portfolio.cash, 0.0) / (fill * (1.0 + self.fee_rate))
            qty = min(qty, affordable)
            if self.risk.qty_step:
                qty = math.floor(qty / self.risk.qty_step) * self.risk.qty_step
        if qty <= 0:
            return None
        return portfolio.open_position(
            symbol=sig.symbol, direction=sig.direction, qty=qty,
            fill_price=fill, ts=ts, stop=sig.stop, targets=sig.targets,
            atr=sig.atr, strategy=sig.strategy, score=sig.score,
            fee=self.fee(qty * fill),
        )

    def manage_bar(self, portfolio: Portfolio, pos: Position, bar: BarView) -> list[Trade]:
        """Apply the fill model to one closed bar. Returns completed trades."""
        done: list[Trade] = []
        s = pos.sign
        o, h, l, c = bar.open, bar.high, bar.low, bar.close
        pos.last_managed_ts = bar.ts

        def market_exit(ref: float) -> float:
            return ref * (1.0 - s * self.slip)

        # 1) stop first (conservative)
        if s * (o - pos.stop) <= 0:
            px = market_exit(o)
            t = portfolio.close_partial(pos, pos.qty, px, self.fee(pos.qty * px), bar.ts, "stop_gap")
            if t:
                done.append(t)
            return done
        if (s == 1 and l <= pos.stop) or (s == -1 and h >= pos.stop):
            px = market_exit(pos.stop)
            t = portfolio.close_partial(pos, pos.qty, px, self.fee(pos.qty * px), bar.ts, "stop")
            if t:
                done.append(t)
            return done

        # 2) first target: partial scale-out
        if not pos.tp1_done and pos.targets:
            t1 = pos.targets[0]
            if (s == 1 and h >= t1) or (s == -1 and l <= t1):
                px = o if s * (o - t1) >= 0 else t1  # favourable gap improves the fill
                qty = pos.qty * float(self.cfg.tp1_fraction)
                if pos.qty - qty < _MIN_REMAINDER:
                    qty = pos.qty
                t = portfolio.close_partial(pos, qty, px, self.fee(qty * px), bar.ts, "tp1")
                pos.tp1_done = True
                if t:
                    done.append(t)
                    return done
                if self.cfg.breakeven_after_tp1:
                    pos.stop = max(pos.stop, pos.entry_price) if s == 1 else min(pos.stop, pos.entry_price)

        # 3) final target on the remainder
        if (
            pos.qty > _MIN_REMAINDER
            and self.cfg.exit_at_final_target
            and pos.tp1_done
            and len(pos.targets) >= 2
        ):
            tf = pos.targets[-1]
            if (s == 1 and h >= tf) or (s == -1 and l <= tf):
                px = o if s * (o - tf) >= 0 else tf
                t = portfolio.close_partial(pos, pos.qty, px, self.fee(pos.qty * px), bar.ts, "target")
                if t:
                    done.append(t)
                    return done

        # 4) chandelier trail on the close
        if pos.qty > _MIN_REMAINDER:
            pos.high_water = max(pos.high_water, c) if s == 1 else min(pos.high_water, c)
            if (pos.tp1_done or self.cfg.trail_from_entry) and math.isfinite(bar.atr) and bar.atr > 0:
                trail = pos.high_water - s * float(self.cfg.trail_atr_mult) * bar.atr
                pos.stop = max(pos.stop, trail) if s == 1 else min(pos.stop, trail)
        return done
