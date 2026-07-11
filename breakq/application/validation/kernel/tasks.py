"""Task and record vocabulary for the validation kernel.

A :class:`TaskSpec` is a *recipe*: everything needed to reproduce one backtest
evaluation deterministically — config overrides, symbol subset, time window,
data transform, friction scaling, or the random-entry null.  Recipes are what
travel to worker processes (never DataFrames, never strategy objects), and the
canonical hash of a recipe is the memoization key: two suites requesting the
same evaluation execute it once.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

CAPTURE_SUMMARY = "summary"
CAPTURE_FULL = "full"


@dataclass(frozen=True)
class TransformSpec:
    """A seeded, worker-side data transform (see kernel/transforms.py)."""
    name: str                      # identity | permute_bars | noise | drop_bars | symbol_outage
    seed: int = 0
    params: tuple = ()             # sorted (key, value) pairs — hashable & picklable

    def param_dict(self) -> dict:
        return dict(self.params)

    @staticmethod
    def make(name: str, seed: int = 0, **params) -> "TransformSpec":
        return TransformSpec(name, seed, tuple(sorted(params.items())))


@dataclass(frozen=True)
class NullEntrySpec:
    """Random-entry null: entries matched per (symbol, direction) in count to
    the baseline's, with the candidate's exact exit/risk mechanics."""
    seed: int
    entry_counts: tuple            # sorted ((symbol, direction), count) pairs

    @staticmethod
    def make(seed: int, counts: dict) -> "NullEntrySpec":
        return NullEntrySpec(seed, tuple(sorted(counts.items())))


@dataclass(frozen=True)
class TaskSpec:
    """One reproducible evaluation request."""
    task_id: str                                   # "<suite>/<kind>/<index>" — for reporting
    overrides: tuple = ()                          # sorted (dotted_key, str_value) pairs
    symbols: tuple | None = None                   # None = whole universe
    window: tuple = (None, None)                   # (start_iso, end_iso); None = open end
    transform: TransformSpec | None = None
    null_entry: NullEntrySpec | None = None
    friction_scale: float = 1.0                    # multiplies slippage/fees/spreads/financing
    simulated_capital: float | None = None         # TCA capacity point
    capture: str = CAPTURE_SUMMARY

    def cache_key(self) -> str:
        """Canonical identity of the *evaluation* (capture level excluded — a
        FULL result can always serve a SUMMARY request)."""
        payload = {
            "overrides": list(self.overrides),
            "symbols": list(self.symbols) if self.symbols is not None else None,
            "window": list(self.window),
            "transform": (
                [self.transform.name, self.transform.seed, list(self.transform.params)]
                if self.transform else None
            ),
            "null_entry": (
                [self.null_entry.seed, list(self.null_entry.entry_counts)]
                if self.null_entry else None
            ),
            "friction_scale": self.friction_scale,
            "simulated_capital": self.simulated_capital,
        }
        blob = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def overrides_from(mapping: dict[str, Any]) -> tuple:
        return tuple(sorted((str(k), str(v)) for k, v in mapping.items()))


@dataclass
class TradeLite:
    """The trade fields the suites consume (picklable, engine-decoupled)."""
    symbol: str
    strategy: str
    direction: str
    pnl: float
    r_multiple: float
    entry_time: str
    exit_time: str
    reason: str


@dataclass
class EvalRecord:
    """The result of executing one TaskSpec."""
    key: str
    task_id: str
    ok: bool
    error: str | None = None
    metrics: dict = field(default_factory=dict)
    n_trades: int = 0
    n_symbols: int = 0
    n_bars: int = 0
    returns: np.ndarray | None = None       # per-bar simple returns, trimmed to the window
    return_index: np.ndarray | None = None  # int64 epoch-ns timestamps aligned to `returns`
    trades: list[TradeLite] | None = None   # capture == "full" only
    equity: pd.Series | None = None         # capture == "full" only
    window: tuple = (None, None)
    elapsed_s: float = 0.0

    # ── convenience accessors used across suites ─────────────────────────────
    def metric(self, key: str, default: float = float("nan")) -> float:
        try:
            return float(self.metrics.get(key, default))
        except (TypeError, ValueError):
            return default

    @property
    def sharpe(self) -> float:
        return self.metric("sharpe", 0.0)

    @property
    def profit_factor(self) -> float:
        return self.metric("profit_factor", 0.0)

    @property
    def total_return(self) -> float:
        return self.metric("total_return", 0.0)

    def returns_series(self) -> pd.Series:
        if self.returns is None or self.return_index is None:
            return pd.Series(dtype=float)
        idx = pd.DatetimeIndex(pd.to_datetime(self.return_index, utc=True))
        return pd.Series(self.returns.astype(float), index=idx)

    def r_multiples(self) -> np.ndarray:
        if not self.trades:
            return np.empty(0)
        return np.asarray([t.r_multiple for t in self.trades], dtype=float)
