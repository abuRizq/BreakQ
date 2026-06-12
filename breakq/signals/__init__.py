from .base import Strategy
from .breakout import DonchianBreakout
from .features import enrich
from .momentum import MomentumPullback
from .scoring import build_signal, composite, grade, rs_rank
from .squeeze import SqueezeBreakout

REGISTRY = {
    DonchianBreakout.name: DonchianBreakout,
    SqueezeBreakout.name: SqueezeBreakout,
    MomentumPullback.name: MomentumPullback,
}

__all__ = [
    "Strategy", "DonchianBreakout", "SqueezeBreakout", "MomentumPullback",
    "enrich", "build_signal", "composite", "grade", "rs_rank", "REGISTRY",
]
