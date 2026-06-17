"""The WFO-CV execution surface — calendar-aware slicing of REAL data.

Like the QSIM harness, this loads the universe once and runs the **same**
production :class:`~breakq.backtest.engine.Backtester` on demand, so every WFO-CV
verdict speaks about the deployed strategy and inherits the no-lookahead /
one-pipeline invariant.  It differs in *how* it slices: QSIM cuts fractional
``[lo, hi]`` spans per symbol, whereas walk-forward / purged-CV / CPCV need
**calendar-aligned** windows (a "6-month OOS block" must mean the same wall-clock
span across every asset).  So this harness slices by UTC *timestamp*
(``df.loc[start:end]``), which also handles assets with unequal histories
gracefully — a symbol simply contributes no bars to a window predating its
listing.

Every window is re-run **cold and independently** (no pre-slice indicator warm
state bleeds across a boundary), exactly as QSIM's walk-forward does; the
strategy is fixed-parameter, so the in-sample window measures the IS economics of
the deployed config rather than re-fitting it.  This is the conservative,
leak-free choice and matches the project's existing philosophy.

The decoupled :class:`~breakq.qsim.harness.EvalResult` view and ``build_strategies``
are reused verbatim (zero duplication); the engines depend only on that view.
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from ..backtest import Backtester
from breakq.shared.config import EngineConfig
from breakq.domain.telemetry import NullLedgerWriter
from ..qsim.harness import EvalResult, build_strategies
from breakq.shared.timeframes import bars_per_year

log = logging.getLogger(__name__)

__all__ = ["WFOCVHarness", "EvalResult", "build_strategies"]


class WFOCVHarness:
    """Owns the real OHLCV universe and evaluates the pipeline on a time slice."""

    def __init__(self, base_cfg: EngineConfig, data: dict,
                 timeframe: str | None = None, calendar: str = "crypto"):
        if not data:
            raise ValueError("WFOCVHarness requires at least one symbol of data")
        self.base_cfg = base_cfg
        self.data = data
        self.timeframe = timeframe or base_cfg.scan.timeframe
        self.calendar = calendar
        self.bars_per_year = bars_per_year(self.timeframe, self._cal_regime())
        starts = [df.index[0] for df in data.values()]
        ends = [df.index[-1] for df in data.values()]
        self.t_min = min(starts)
        self.t_max = max(ends)

    # ── introspection ────────────────────────────────────────────────
    def _cal_regime(self) -> str:
        return "equities" if str(self.calendar).lower() in ("equities", "nyse") else "crypto"

    def symbols(self) -> list:
        return list(self.data)

    def n_bars(self) -> int:
        return max(len(df) for df in self.data.values())

    def min_bars(self) -> int:
        return min(len(df) for df in self.data.values())

    def bars_per_month(self) -> float:
        return self.bars_per_year / 12.0

    def span_months(self) -> float:
        return (self.t_max - self.t_min).total_seconds() / (365.25 * 86400.0 / 12.0)

    # ── the one execution surface ────────────────────────────────────
    def evaluate(self, start: pd.Timestamp | None = None, end: pd.Timestamp | None = None,
                 symbols: list | None = None, strategies: list | None = None,
                 cfg: EngineConfig | None = None, label: str = "",
                 min_bars: int = 2) -> EvalResult:
        """Run the backtester on ``[start, end]`` (inclusive) over a symbol subset.

        Args:
            start, end: UTC timestamps bounding the slice (``None`` = open bound).
            symbols:    subset of the universe (``None`` = full universe).
            strategies: pre-built strategy instances (``None`` = build from cfg).
            cfg:        engine config (``None`` = base config).
            label:      free-text tag echoed back on the result.
            min_bars:   symbols contributing fewer bars to the slice are dropped.
        """
        cfg = cfg or self.base_cfg
        strategies = strategies if strategies is not None else build_strategies(cfg.strategies)
        syms = symbols if symbols is not None else list(self.data)

        sub: dict = {}
        for s in syms:
            df = self.data.get(s)
            if df is None:
                continue
            d = df
            if start is not None:
                d = d[d.index >= start]
            if end is not None:
                d = d[d.index <= end]
            if len(d) < min_bars:
                continue
            sub[s] = d.copy()
        if not sub:
            return EvalResult(label=label, metrics={}, trades=[], n_symbols=0, n_bars=0)

        bt = Backtester(strategies, cfg, calendar=self.calendar, ledger=NullLedgerWriter())
        res = bt.run(copy.deepcopy(sub), self.timeframe)
        equity = res.equity if isinstance(res.equity, pd.Series) else None
        return EvalResult(
            label=label,
            metrics=dict(res.metrics),
            trades=list(res.trades),
            n_symbols=len(sub),
            n_bars=int(min(len(d) for d in sub.values())),
            equity=equity,
            extras={"start": str(start) if start is not None else None,
                    "end": str(end) if end is not None else None,
                    "signals_total": res.signals_total,
                    "signals_dropped": res.signals_dropped},
        )
