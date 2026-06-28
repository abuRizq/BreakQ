"""ATR-based trade levels and fixed-fractional position sizing."""
from __future__ import annotations

import math
from dataclasses import dataclass

from breakq.domain.models import dir_sign


@dataclass(frozen=True)
class Levels:
    entry: float
    stop: float
    targets: tuple


def make_levels(direction: str, entry: float, atr_value: float, risk_cfg) -> Levels:
    """Stop at `stop_atr_mult` ATRs against the trade; targets at the
    configured R multiples of that initial risk."""
    s = dir_sign(direction)
    risk = float(risk_cfg.stop_atr_mult) * float(atr_value)
    stop = entry - s * risk
    targets = tuple(entry + s * r * risk for r in risk_cfg.target_r_multiples)
    return Levels(entry=float(entry), stop=float(stop), targets=targets)


def round_to_step(qty: float, step: float) -> float:
    """Round *qty* down to a whole multiple of *step* (a no-op when step <= 0).
    The single home for lot-size rounding, shared by sizing and the execution
    simulator's margin/affordability caps."""
    step = float(step or 0.0)
    if step > 0:
        return math.floor(qty / step) * step
    return qty


def position_size(equity: float, entry: float, stop: float, risk_cfg,
                  scale: float = 1.0) -> float:
    """Fixed-fractional sizing: risk `risk_per_trade` of equity per trade,
    capped at `max_position_pct` of equity in notional, optionally rounded
    down to `qty_step`.

    *scale* (default 1.0 => unchanged) multiplies BOTH the risk-based qty and the
    notional cap — the responsive floor-throttle's de-risking factor."""
    per_unit = abs(float(entry) - float(stop))
    if per_unit <= 0 or equity <= 0 or entry <= 0:
        return 0.0
    qty = equity * float(risk_cfg.risk_per_trade) / per_unit
    max_qty = equity * float(risk_cfg.max_position_pct) / float(entry)
    qty = scale * min(qty, max_qty)        # scale<=0 => qty<=0 => clamped below
    return max(round_to_step(qty, risk_cfg.qty_step), 0.0)
