from .base import Strategy
from .breakout import DonchianBreakout
from .compression import CompressionExpansion
from .features import enrich
from .scoring import build_signal, composite, grade, rs_rank
from .session_orb import SessionORB
from .snapback import SnapBack
from .tsmom import TimeSeriesMomentum

REGISTRY = {
    DonchianBreakout.name: DonchianBreakout,
    CompressionExpansion.name: CompressionExpansion,
    TimeSeriesMomentum.name: TimeSeriesMomentum,
    SnapBack.name: SnapBack,
    SessionORB.name: SessionORB,
}

__all__ = [
    "Strategy", "DonchianBreakout", "CompressionExpansion",
    "TimeSeriesMomentum", "SnapBack", "SessionORB",
    "enrich", "build_signal", "composite", "grade", "rs_rank", "REGISTRY",
]
