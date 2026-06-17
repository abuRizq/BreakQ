"""The QSIM orchestrator — wires the four engines into one Structural-Immunity
verdict.

The matrix runs a single baseline backtest, hands the shared
:class:`~breakq.qsim.harness.QSIMHarness` (and that baseline) to each engine, and
folds their verdicts into one overall result with a strict "worst wins" rule:

    IMMUNE       every enabled engine PASSed.
    CONDITIONAL  no engine FAILed, but at least one WARNed.
    FRAGILE      at least one engine FAILed — illusory profit / curve-fit risk.

Each engine perturbs exactly one input axis of the *same* production pipeline, so
the verdict speaks about the deployed strategy, not a proxy.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from breakq.shared.config import EngineConfig
from .harness import QSIMHarness
from .loo import LeaveOneOutIsolator
from .perturbation import ParameterPerturbationEngine
from .result import FAIL, PASS, SKIP, WARN, EngineReport, worst_verdict
from .significance import SignificanceGate
from .walkforward import WalkForwardValidator

log = logging.getLogger(__name__)

# Overall verdict labels (derived from the worst engine verdict).
IMMUNE = "IMMUNE"
CONDITIONAL = "CONDITIONAL"
FRAGILE = "FRAGILE"
INCONCLUSIVE = "INCONCLUSIVE"

_OVERALL = {PASS: IMMUNE, WARN: CONDITIONAL, FAIL: FRAGILE, SKIP: INCONCLUSIVE}


@dataclass
class QSIMReport:
    """Aggregate result of a full QSIM evaluation."""

    overall: str                      # IMMUNE / CONDITIONAL / FRAGILE / INCONCLUSIVE
    engines: list                     # list[EngineReport]
    baseline: dict = field(default_factory=dict)   # baseline metrics snapshot
    context: dict = field(default_factory=dict)    # universe / timeframe / config tag
    elapsed_s: float = 0.0
    created: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def immune(self) -> bool:
        return self.overall == IMMUNE

    @property
    def fragile(self) -> bool:
        return self.overall == FRAGILE

    @property
    def score(self) -> float:
        scored = [e.score for e in self.engines if e.verdict != SKIP]
        return round(sum(scored) / len(scored), 4) if scored else 0.0

    def by_key(self) -> dict:
        return {e.key: e for e in self.engines}

    def summary(self) -> dict:
        """Compact agent-tier view (no bulky per-engine ``details``)."""
        return {
            "schema": "qsim/1",
            "overall": self.overall,
            "score": self.score,
            "created": self.created,
            "elapsed_s": round(self.elapsed_s, 2),
            "context": self.context,
            "baseline": self.baseline,
            "engines": [e.summary() for e in self.engines],
        }

    def to_dict(self) -> dict:
        """Full machine-tier view (includes every engine's ``details``)."""
        d = self.summary()
        d["engines"] = [e.to_dict() for e in self.engines]
        return d


_BASELINE_KEYS = (
    "trades", "sharpe", "sortino", "profit_factor", "total_return",
    "max_drawdown", "calmar", "win_rate", "avg_r", "cagr",
)


def _baseline_snapshot(baseline) -> dict:
    out = {k: baseline.metrics.get(k) for k in _BASELINE_KEYS if k in baseline.metrics}
    out["n_symbols"] = baseline.n_symbols
    out["n_bars"] = baseline.n_bars
    out["n_trades"] = baseline.n_trades
    return out


class QSIMMatrix:
    """Build with a harness + QSIM config, then :meth:`run`."""

    def __init__(self, harness: QSIMHarness, cfg: EngineConfig):
        self.harness = harness
        self.cfg = cfg
        q = cfg.qsim
        self.perturbation = ParameterPerturbationEngine(q.perturbation, seed=q.seed)
        self.walkforward = WalkForwardValidator(q.walkforward)
        self.loo = LeaveOneOutIsolator(q.leave_one_out)
        self.significance = SignificanceGate(q.significance, seed=q.seed)

    def run(self, progress=None) -> QSIMReport:
        """Run baseline + all four engines.

        Args:
            progress: optional ``callable(stage: str)`` for UI feedback.
        """
        t0 = time.time()
        q = self.cfg.qsim

        def tick(stage: str):
            log.info("qsim: %s", stage)
            if progress:
                progress(stage)

        tick("baseline backtest")
        baseline = self.harness.evaluate(label="baseline")

        # Significance is cheapest (reads baseline trades) -> run it first so a
        # pure-noise strategy short-circuits when fail_fast is on.  Ordered
        # execution with optional fail-fast.
        engines: list = []

        def step(stage: str, fn) -> EngineReport:
            tick(stage)
            rep = fn()
            engines.append(rep)
            return rep

        sig = step("statistical significance gate", lambda: self.significance.run(baseline))
        if q.fail_fast and sig.failed:
            return self._finalize(engines, baseline, t0)

        wf = step("walk-forward degradation", lambda: self.walkforward.run(self.harness, baseline))
        if q.fail_fast and wf.failed:
            return self._finalize(engines, baseline, t0)

        loo = step("leave-one-out isolation", lambda: self.loo.run(self.harness, baseline))
        if q.fail_fast and loo.failed:
            return self._finalize(engines, baseline, t0)

        step("parameter perturbation (fragility scan)",
             lambda: self.perturbation.run(self.harness, baseline))

        return self._finalize(engines, baseline, t0)

    def _finalize(self, engines: list, baseline, t0: float) -> QSIMReport:
        overall = _OVERALL[worst_verdict([e.verdict for e in engines])]
        ctx = {
            "symbols": self.harness.symbols(),
            "timeframe": self.harness.timeframe,
            "n_bars": self.harness.n_bars(),
            "strategies": sorted(
                k for k, v in self.cfg.strategies.items() if (v or {}).get("enabled", True)
            ),
        }
        return QSIMReport(
            overall=overall,
            engines=engines,
            baseline=_baseline_snapshot(baseline),
            context=ctx,
            elapsed_s=time.time() - t0,
        )
