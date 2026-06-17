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


def position_size(equity: float, entry: float, stop: float, risk_cfg) -> float:
    """Fixed-fractional sizing: risk `risk_per_trade` of equity per trade,
    capped at `max_position_pct` of equity in notional, optionally rounded
    down to `qty_step`."""
    per_unit = abs(float(entry) - float(stop))
    if per_unit <= 0 or equity <= 0 or entry <= 0:
        return 0.0
    qty = equity * float(risk_cfg.risk_per_trade) / per_unit
    max_qty = equity * float(risk_cfg.max_position_pct) / float(entry)
    qty = min(qty, max_qty)
    step = float(risk_cfg.qty_step or 0.0)
    if step > 0:
        qty = math.floor(qty / step) * step
    return max(qty, 0.0)
