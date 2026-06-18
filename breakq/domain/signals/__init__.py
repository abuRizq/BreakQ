from .base import Strategy
from .breakout import DonchianBreakout
from .meanreversion import MeanReversion
from .features import enrich
from .scoring import build_signal, composite, grade, rs_rank

REGISTRY = {
    DonchianBreakout.name: DonchianBreakout,
    MeanReversion.name: MeanReversion,
}

__all__ = [
    "Strategy", "DonchianBreakout", "MeanReversion",
    "enrich", "build_signal", "composite", "grade", "rs_rank", "REGISTRY",
]
