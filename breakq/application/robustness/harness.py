"""The shared robustness harness kernel — the single execution surface the
validation protocols (QSIM, WFO-CV) build upon.

Every engine stresses the strategy by transforming exactly one input axis; the
harness runs the **same** :class:`~breakq.application.backtest.engine.Backtester`
pipeline used by ``breakq backtest`` — same ``enrich`` -> ``compute`` ->
``components`` -> scoring -> portfolio loop — so a robustness verdict speaks about
the production strategy, not a re-implementation.  This preserves the project's
central no-lookahead / one-pipeline invariant.

The protocols differ only in *how* they slice (fractional ``[lo, hi]`` spans vs
calendar-aligned ``[start, end]`` windows) and in how they report a full-universe
bar count (``min`` vs ``max``); :class:`BaseHarness` captures everything else —
construction, the universe view, and the ``_run`` body that builds the backtester,
runs it on a fresh deep copy and packages the decoupled :class:`EvalResult` view.
"""
from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field

import pandas as pd

from ..backtest import Backtester
from breakq.shared.config import EngineConfig
from breakq.domain.telemetry import NullLedgerWriter
from breakq.domain.signals import REGISTRY

log = logging.getLogger(__name__)


def build_strategies(strategies_cfg: dict) -> list:
    """Instantiate the enabled strategies from a ``cfg.strategies`` mapping.

    Mirrors ``cli.build_strategies`` but is import-cheap and dict-driven so the
    perturbation engine can rebuild a strategy list from a mutated param vector.
    Unknown strategy *params* still raise (via the ``Strategy`` constructor) —
    typos fail loudly, exactly as in production.
    """
    out = []
    for name, params in (strategies_cfg or {}).items():
        cls = REGISTRY.get(name)
        if cls is None:
            log.warning("robustness: unknown strategy %r in config; skipping", name)
            continue
        if not (params or {}).get("enabled", True):
            continue
        out.append(cls(params))
    if not out:
        raise ValueError("robustness: no strategies enabled")
    return out


# Param keys that are perturbable but must not be (structural switches, lookback
# windows that change the *meaning* not the *tuning*, and the "off" sentinels).
# Everything else numeric is fair game.  We never perturb booleans/tuples.
_OFF_SENTINELS = (99.0, 999.0, 1000.0, 1.01, 200.0)


def numeric_params(strategies_cfg: dict, allow: list | None = None,
                   include_defaults: bool = False) -> dict:
    """Map ``{strategy: {param: value}}`` of the *tunable* numeric scalar params.

    These are the optimized knobs whose robustness the Fragility Scanner probes.
    By default the scope is the params a researcher *explicitly set* in the
    config — the genuine curve-fit ("lucky cell") risk surface — not the inert
    framework defaults.  ``include_defaults=True`` widens to every merged param.

    Excluded in all cases: booleans, tuples/lists, exact zeros (a relative
    perturbation of 0 is meaningless) and effectively-disabled "off sentinels"
    (e.g. ``max_adx: 99``).  An explicit ``allow`` list further restricts the set.
    """
    out: dict = {}
    allow_set = set(allow or [])
    for name, params in (strategies_cfg or {}).items():
        cls = REGISTRY.get(name)
        if cls is None or not (params or {}).get("enabled", True):
            continue
        if include_defaults:
            source = {**cls.DEFAULTS, **{k: v for k, v in (params or {}).items()
                                         if k not in ("enabled", "exclude_symbols")}}
        else:
            source = {k: v for k, v in (params or {}).items()
                      if k not in ("enabled", "exclude_symbols")}
        chosen: dict = {}
        for key, val in source.items():
            if allow_set and key not in allow_set:
                continue
            if isinstance(val, bool):
                continue
            if not isinstance(val, (int, float)):
                continue
            if float(val) == 0.0 or float(val) in _OFF_SENTINELS:
                continue
            chosen[key] = val
        if chosen:
            out[name] = chosen
    return out


@dataclass
class EvalResult:
    """A decoupled, stable view of one backtest run for the engines to consume."""

    label: str
    metrics: dict
    trades: list                 # list[breakq.domain.models.Trade]
    n_symbols: int
    n_bars: int
    equity: object = None        # pd.Series | None
    extras: dict = field(default_factory=dict)

    @property
    def n_trades(self) -> int:
        return len(self.trades)

    @property
    def sharpe(self) -> float:
        return float(self.metrics.get("sharpe", 0.0))

    @property
    def profit_factor(self) -> float:
        return float(self.metrics.get("profit_factor", 0.0))

    @property
    def total_return(self) -> float:
        return float(self.metrics.get("total_return", 0.0))

    @property
    def max_drawdown(self) -> float:
        return float(self.metrics.get("max_drawdown", 0.0))

    def metric(self, key: str) -> float:
        return float(self.metrics.get(key, 0.0))

    def is_profitable(self, sharpe_floor: float = 0.0, pf_floor: float = 1.0) -> bool:
        return self.sharpe > sharpe_floor and self.profit_factor > pf_floor

    def trades_by_strategy(self) -> dict:
        out: dict = {}
        for t in self.trades:
            out.setdefault(t.strategy, []).append(t)
        return out

    def trades_by_symbol(self) -> dict:
        out: dict = {}
        for t in self.trades:
            out.setdefault(t.symbol, []).append(t)
        return out


class BaseHarness:
    """Owns the loaded universe and runs the shared pipeline on demand.

    Data is loaded once; each evaluation slices a fresh copy so runs never
    cross-contaminate.  Subclasses implement their own ``evaluate`` (the slicing
    policy) and call the protected :meth:`_run` to execute the backtester and
    package the result.  Engines depend only on :class:`EvalResult`, decoupling
    them from the backtest engine's internal ``BacktestResult``.
    """

    def __init__(self, base_cfg: EngineConfig, data: dict,
                 timeframe: str | None = None, calendar: str = "crypto"):
        if not data:
            raise ValueError(f"{type(self).__name__} requires at least one symbol of data")
        self.base_cfg = base_cfg
        self.data = data
        self.timeframe = timeframe or base_cfg.scan.timeframe
        self.calendar = calendar

    # ── introspection ────────────────────────────────────────────────
    def symbols(self) -> list:
        return list(self.data)

    def n_bars(self) -> int:
        """Full-universe bar count.  Overridden per protocol (min vs max)."""
        raise NotImplementedError

    # ── the one execution surface ────────────────────────────────────
    def _run(self, strategies: list, cfg: EngineConfig, sub: dict, label: str,
             extras: dict | None = None) -> EvalResult:
        """Build the production backtester, run it on a fresh deep copy of the
        already-sliced ``sub`` universe, and package the decoupled view.

        ``sub`` must be non-empty (subclasses return an empty :class:`EvalResult`
        when their slice yields no symbols).  ``extras`` is merged over the
        always-present signal counters echoed back on the result.
        """
        bt = Backtester(strategies, cfg, calendar=self.calendar, ledger=NullLedgerWriter())
        res = bt.run(copy.deepcopy(sub), self.timeframe)
        equity = res.equity if isinstance(res.equity, pd.Series) else None
        merged = {"signals_total": res.signals_total, "signals_dropped": res.signals_dropped}
        if extras:
            merged.update(extras)
        return EvalResult(
            label=label,
            metrics=dict(res.metrics),
            trades=list(res.trades),
            n_symbols=len(sub),
            n_bars=int(min(len(d) for d in sub.values())),
            equity=equity,
            extras=merged,
        )
