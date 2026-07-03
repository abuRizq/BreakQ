"""Strategy interface and scalar scoring helpers."""
from __future__ import annotations

import math
from abc import ABC, abstractmethod

import pandas as pd


def nz(x, default: float = 0.0) -> float:
    """NaN/None-safe float coercion."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return default
    return x if math.isfinite(x) else default


def clip01(x: float) -> float:
    x = nz(x)
    return min(1.0, max(0.0, x))


def sig01(x: float) -> float:
    """Logistic squash to (0, 1)."""
    x = max(-30.0, min(30.0, nz(x)))
    return 1.0 / (1.0 + math.exp(-x))


def hump(x: float, center: float, width: float) -> float:
    """Gaussian bump: 1 at `center`, decaying with `width`. Rewards
    'just right' values and penalizes both extremes."""
    x = nz(x, default=center + 10 * width)
    return math.exp(-((x - center) ** 2) / (2.0 * width ** 2))


class Strategy(ABC):
    """A setup detector.

    compute() returns (long_mask, short_mask, frame) where the masks are
    boolean Series aligned to the frame index: True at bar i means the setup
    triggered on the close of bar i (using info from bars <= i only).
    components() is evaluated lazily at fired bars and returns normalized
    [0, 1] quality components keyed by the shared scoring vocabulary:
    trend / velocity / volume / quality / structure.
    explain() (optional) re-evaluates the same entry gates as scalars at one
    bar and returns GateChecks for the narration layer; implementations must
    keep it consistent with compute(): all checks pass <=> the mask is True.
    """

    name: str = "base"
    DEFAULTS: dict = {}

    def __init__(self, params: dict | None = None):
        self.exclude_symbols = set((params or {}).get("exclude_symbols", []))
        merged = {**self.DEFAULTS, **{k: v for k, v in (params or {}).items() if k not in ("enabled", "exclude_symbols")}}
        unknown = set(merged) - set(self.DEFAULTS)
        if unknown:
            raise ValueError(f"{self.name}: unknown params {sorted(unknown)}")
        self.p = merged

    @abstractmethod
    def compute(self, fdf: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
        ...

    @abstractmethod
    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        ...

    def explain(self, fdf: pd.DataFrame, i: int, direction: str) -> list:
        """Gate-by-gate scalar diagnosis of bar *i* for the narration layer
        (list of ``narration.GateCheck``).  The conjunction of the returned
        checks' ``passed`` flags must equal the compute() mask at *i*.  The
        frame must already carry the strategy's compute() columns.  Default:
        no diagnostics (the narrator falls back to a generic message)."""
        return []

    @staticmethod
    def _fresh(mask: pd.Series) -> pd.Series:
        """Keep only the first bar of each run of consecutive True values."""
        return mask & ~mask.shift(1, fill_value=False)
