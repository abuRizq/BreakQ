"""The random-entry null strategy.

The strongest "is the ENTRY logic doing anything?" control: keep the
candidate's exact exit/risk mechanics (stops, targets, TP1, trail, sizing,
governor) but replace its entries with seeded random bars matched per
(symbol, direction) in COUNT to the baseline's actual entries.  If the
candidate's expectancy does not clear the upper tail of the null distribution,
the entries carry no information — the PnL was the exit engine riding market
drift.

The strategy is a validation-only tool: it is constructed directly by the
kernel worker (never registered in the production REGISTRY) and scores every
fired bar identically, so with ``risk.min_score`` neutralized the engine
admits each random entry through the same downstream path as a real one.
"""
from __future__ import annotations

import hashlib

import numpy as np
import pandas as pd

from breakq.domain.signals.base import Strategy


class RandomEntryNull(Strategy):
    """Seeded random entries, count-matched to a baseline per (symbol, direction)."""

    name = "random_entry_null"
    DEFAULTS: dict = {}

    def __init__(self, entry_counts: dict[tuple[str, str], int], seed: int,
                 warmup_bars: int = 210):
        # Deliberately do NOT call super().__init__ — the base merges params
        # over DEFAULTS and validates names; the null carries structured state.
        self.params = {}
        self._counts = dict(entry_counts)
        self._seed = int(seed)
        self._warmup = int(warmup_bars)
        self._current_symbol: str | None = None

    # The kernel tells the null which symbol's frame it is about to see;
    # Strategy.compute has no symbol argument, so the engine-facing wrapper
    # (see worker._SymbolAwareNull) pins it per frame via the frame itself.
    def _rng_for(self, symbol: str) -> np.random.Generator:
        digest = hashlib.sha256(f"{self._seed}:{symbol}".encode()).digest()
        return np.random.default_rng(int.from_bytes(digest[:8], "little"))

    def _symbol_of(self, fdf: pd.DataFrame) -> str:
        sym = fdf.attrs.get("symbol")
        return str(sym) if sym is not None else ""

    def compute(self, fdf: pd.DataFrame):
        sym = self._symbol_of(fdf)
        n = len(fdf)
        long_mask = pd.Series(False, index=fdf.index)
        short_mask = pd.Series(False, index=fdf.index)
        lo = min(self._warmup, max(n - 1, 0))
        eligible = np.arange(lo, n)
        if eligible.size:
            rng = self._rng_for(sym)
            for direction, mask in (("long", long_mask), ("short", short_mask)):
                want = int(self._counts.get((sym, direction), 0))
                k = min(want, eligible.size)
                if k > 0:
                    picks = rng.choice(eligible, size=k, replace=False)
                    mask.iloc[np.sort(picks)] = True
        return long_mask, short_mask, fdf

    def components(self, fdf: pd.DataFrame, i: int, direction: str) -> dict:
        # Neutral quality everywhere: the null must not interact with scoring.
        return {"trend": 0.5, "velocity": 0.5, "volume": 0.5,
                "quality": 0.5, "structure": 0.5}


def entry_counts_from_trades(trades) -> dict[tuple[str, str], int]:
    """Per-(symbol, direction) entry counts from baseline TradeLite records."""
    counts: dict[tuple[str, str], int] = {}
    for t in trades or ():
        key = (t.symbol, t.direction)
        counts[key] = counts.get(key, 0) + 1
    return counts
