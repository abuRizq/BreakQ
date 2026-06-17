"""The QSIM backtest harness — the single execution surface the four engines
share.

Every engine stresses the strategy by transforming exactly one input axis:

    * perturbation  -> a mutated parameter vector (``strategies`` argument)
    * walk-forward  -> a time slice (``lo`` / ``hi`` fractions)
    * leave-one-out -> a symbol subset (``symbols`` argument)
    * significance  -> (no re-run; reads the baseline trade list)

The harness runs the **same** :class:`~breakq.application.backtest.engine.Backtester`
pipeline used by ``breakq backtest`` — same ``enrich`` -> ``compute`` ->
``components`` -> scoring -> portfolio loop — so a QSIM verdict speaks about the
production strategy, not a re-implementation.  This preserves the project's
central no-lookahead / one-pipeline invariant.

The decoupled :class:`EvalResult` view and the ``build_strategies`` /
``numeric_params`` helpers now live in the robustness kernel
(:mod:`breakq.application.robustness.harness`) and are re-exported here so the
existing ``breakq.application.qsim.harness`` import paths stay stable.
"""
from __future__ import annotations

from breakq.shared.config import EngineConfig
from ..robustness.harness import (  # noqa: F401 — re-exported for the stable import path
    BaseHarness,
    EvalResult,
    _OFF_SENTINELS,
    build_strategies,
    numeric_params,
)

__all__ = ["QSIMHarness", "EvalResult", "build_strategies", "numeric_params"]


class QSIMHarness(BaseHarness):
    """Owns the loaded data and runs the shared pipeline on demand.

    Data is loaded once; each ``evaluate`` call slices a fresh copy so runs never
    cross-contaminate.  Engines depend only on :class:`EvalResult`, decoupling
    them from the backtest engine's internal ``BacktestResult``.
    """

    def n_bars(self) -> int:
        return min(len(df) for df in self.data.values())

    # ── the one execution surface ────────────────────────────────────
    def evaluate(self, strategies: list | None = None, cfg: EngineConfig | None = None,
                 symbols: list | None = None, lo: float = 0.0, hi: float = 1.0,
                 label: str = "") -> EvalResult:
        """Run the backtester on a symbol subset and fractional time slice.

        Args:
            strategies: pre-built strategy instances (perturbation passes a
                mutated set); ``None`` builds from ``cfg.strategies``.
            cfg:        engine config; ``None`` uses the base config.
            symbols:    symbol subset; ``None`` uses the full universe.
            lo, hi:     fractional [0, 1] time-slice bounds applied per symbol.
            label:      free-text tag echoed back on the result.
        """
        cfg = cfg or self.base_cfg
        strategies = strategies if strategies is not None else build_strategies(cfg.strategies)
        syms = symbols if symbols is not None else list(self.data)

        lo = max(0.0, min(1.0, float(lo)))
        hi = max(0.0, min(1.0, float(hi)))
        sub: dict = {}
        for s in syms:
            df = self.data.get(s)
            if df is None:
                continue
            n = len(df)
            a, b = int(round(n * lo)), int(round(n * hi))
            if b - a < 2:
                continue
            sub[s] = df.iloc[a:b].copy()
        if not sub:
            return EvalResult(label=label, metrics={}, trades=[], n_symbols=0, n_bars=0)

        return self._run(strategies, cfg, sub, label)
