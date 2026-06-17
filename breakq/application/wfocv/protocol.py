"""The WFO-CV orchestrator — the Hybrid Cross-Validation & Temporal Isolation
protocol.

Runs the production baseline once, then drives the three temporal-isolation
engines over the **same** real-data pipeline and folds their verdicts into one
deterministic, board-ready institutional grade:

    INSTITUTIONAL_GRADE  all gates PASS and the composite robustness index is
                         exceptional — deploy with conviction.
    ROBUST               all gates PASS at a strong index.
    DEPLOYABLE           no gate FAILed (at most a WARN) and the index clears the
                         deployable floor.
    WEAK                 a gate FAILed but the strategy is not pathological, or a
                         WARN with a thin index — needs work before capital.
    OVERFIT              a temporal gate FAILed and the index is low — the edge is
                         an artefact of one path / curve-fit. Do NOT deploy.

The worst gate is a hard ceiling (no strength elsewhere rescues a FAIL above
WEAK); the composite index then bands within that ceiling.  Because every engine
runs the deployed pipeline, the grade speaks about the production strategy and
preserves the no-lookahead invariant.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from breakq.shared.config import EngineConfig
from .cpcv import CombinatorialPurgedCV
from .harness import WFOCVHarness
from .purged_cv import PurgedCVBiasAudit
from .result import SKIP, grade, is_deployable, worst_verdict
from .walkforward import OverlappingWalkForward

log = logging.getLogger(__name__)

# Composite-index weights: the forward temporal test is the headline, the bias
# audit and the path distribution are equal supporting pillars.
_WEIGHTS = {"walkforward": 0.40, "purged_cv": 0.30, "cpcv": 0.30}

_BASELINE_KEYS = (
    "trades", "sharpe", "sortino", "profit_factor", "total_return",
    "max_drawdown", "calmar", "win_rate", "avg_r", "cagr",
)


@dataclass
class WFOCVReport:
    """Aggregate result of a full WFO-CV protocol run."""

    final_verdict: str               # INSTITUTIONAL_GRADE / ROBUST / DEPLOYABLE / WEAK / OVERFIT
    robustness_index: float          # composite 0-100
    engines: list                    # list[EngineReport]
    baseline: dict = field(default_factory=dict)
    context: dict = field(default_factory=dict)
    elapsed_s: float = 0.0
    created: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def deployable(self) -> bool:
        return is_deployable(self.final_verdict)

    @property
    def overfit(self) -> bool:
        return self.final_verdict == "OVERFIT"

    def by_key(self) -> dict:
        return {e.key: e for e in self.engines}

    def summary(self) -> dict:
        return {
            "schema": "wfocv/1",
            "final_verdict": self.final_verdict,
            "robustness_index": self.robustness_index,
            "created": self.created,
            "elapsed_s": round(self.elapsed_s, 2),
            "context": self.context,
            "baseline": self.baseline,
            "engines": [e.summary() for e in self.engines],
        }

    def to_dict(self) -> dict:
        d = self.summary()
        d["engines"] = [e.to_dict() for e in self.engines]
        return d


def _baseline_snapshot(baseline) -> dict:
    out = {k: baseline.metrics.get(k) for k in _BASELINE_KEYS if k in baseline.metrics}
    out["n_symbols"] = baseline.n_symbols
    out["n_bars"] = baseline.n_bars
    out["n_trades"] = baseline.n_trades
    return out


class WFOCVProtocol:
    """Build with a harness + config, then :meth:`run`."""

    def __init__(self, harness: WFOCVHarness, cfg: EngineConfig):
        self.harness = harness
        self.cfg = cfg
        w = cfg.wfocv
        self.walkforward = OverlappingWalkForward(w.walkforward)
        self.purged_cv = PurgedCVBiasAudit(w.purged_cv)
        self.cpcv = CombinatorialPurgedCV(w.cpcv, seed=w.seed)

    def run(self, progress=None) -> WFOCVReport:
        t0 = time.time()

        def tick(stage: str):
            log.info("wfocv: %s", stage)
            if progress:
                progress(stage)

        tick("baseline backtest (full sample)")
        baseline = self.harness.evaluate(label="baseline")

        engines: list = []
        tick("overlapping walk-forward optimization")
        engines.append(self.walkforward.run(self.harness))
        tick("purged K-fold cross-validation & bias audit")
        engines.append(self.purged_cv.run(self.harness, baseline))
        tick("combinatorial purged CV (path simulation)")
        engines.append(self.cpcv.run(self.harness))

        return self._finalize(engines, baseline, t0)

    def _finalize(self, engines: list, baseline, t0: float) -> WFOCVReport:
        w = self.cfg.wfocv
        by_key = {e.key: e for e in engines}

        # composite robustness index (weighted over non-SKIP engines)
        num = den = 0.0
        for key, weight in _WEIGHTS.items():
            e = by_key.get(key)
            if e is None or e.verdict == SKIP:
                continue
            num += weight * float(e.score)
            den += weight
        index = round((num / den) * 100.0, 2) if den > 0 else 0.0

        worst = worst_verdict([e.verdict for e in engines])
        final = grade(
            worst, index,
            institutional_floor=w.institutional_floor,
            robust_floor=w.robust_floor,
            deployable_floor=w.deployable_floor,
            overfit_ceiling=w.overfit_ceiling,
        )

        ctx = {
            "symbols": self.harness.symbols(),
            "timeframe": self.harness.timeframe,
            "n_bars": self.harness.n_bars(),
            "span_months": round(self.harness.span_months(), 1),
            "period": [str(self.harness.t_min), str(self.harness.t_max)],
            "strategies": sorted(
                k for k, v in self.cfg.strategies.items() if (v or {}).get("enabled", True)
            ),
        }
        return WFOCVReport(
            final_verdict=final,
            robustness_index=index,
            engines=engines,
            baseline=_baseline_snapshot(baseline),
            context=ctx,
            elapsed_s=time.time() - t0,
        )
