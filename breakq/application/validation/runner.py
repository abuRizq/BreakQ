"""The validation run orchestrator.

One run = baseline (full capture) -> every selected suite plans its tasks ->
the kernel executes the whole task set in a single deduplicated parallel wave
-> each suite evaluates its own records -> the verdict engine folds the suite
reports -> a ValidationReport.
"""
from __future__ import annotations

import logging
import math
import time

import pandas as pd

from breakq.shared.config import EngineConfig

from .kernel.service import ExecutionService
from .kernel.tasks import EvalRecord
from .ledger import effective_trials, ledger_trial_count
from .report.model import ValidationReport
from .suites.asset import AssetSuite
from .suites.base import RunContext, Suite
from .suites.data_stress import DataStressSuite
from .suites.execution_stress import ExecutionStressSuite
from .suites.fitness import FitnessSuite, fitness_inputs
from .suites.overfit import OverfitSuite
from .suites.parameter import ParameterSuite
from .suites.significance import SignificanceSuite
from .suites.temporal import TemporalSuite
from .verdict import fold

log = logging.getLogger("breakq.validation")

SUITE_REGISTRY: dict[str, type[Suite]] = {
    "significance": SignificanceSuite,
    "fitness": FitnessSuite,
    "temporal": TemporalSuite,
    "overfit": OverfitSuite,
    "parameter": ParameterSuite,
    "asset": AssetSuite,
    "execution": ExecutionStressSuite,
    "data": DataStressSuite,
}


class ValidationError(RuntimeError):
    """A run that cannot even establish a baseline."""


def _baseline_snapshot(rec: EvalRecord) -> dict:
    keys = ("total_return", "cagr", "sharpe", "sortino", "max_drawdown",
            "calmar", "win_rate", "profit_factor", "avg_r", "expectancy_r")
    out = {}
    for k in keys:
        v = rec.metric(k)
        out[k] = round(v, 4) if math.isfinite(v) else None
    out["n_trades"] = rec.n_trades
    out["n_symbols"] = rec.n_symbols
    return out


def run_validation(
    cfg: EngineConfig,
    data: dict[str, pd.DataFrame],
    timeframe: str,
    *,
    calendar: str = "crypto",
    level: str | None = None,
    suites: list[str] | None = None,
    fitness_baseline: dict | None = None,
    grid_trials: int | None = None,
    progress=None,
) -> ValidationReport:
    t0 = time.perf_counter()
    vcfg = cfg.validation
    level = (level or vcfg.level).strip().lower()
    budget = vcfg.budget(level)

    def _tick(stage: str) -> None:
        if progress:
            progress(stage)

    _tick("baseline")
    service = ExecutionService(cfg, data, timeframe, calendar=calendar)
    try:
        baseline = service.baseline()
        if not baseline.ok:
            raise ValidationError(f"baseline backtest failed: {baseline.error}")

        n_trials = effective_trials(
            vcfg.significance.n_trials,
            ledger_trial_count(cfg.paths.runs_dir),
            grid_trials,
        )
        ctx = RunContext(
            cfg=cfg, budget=budget, service=service, baseline=baseline,
            level=level, timeframe=timeframe, calendar=calendar,
            root_seed=vcfg.seed, n_trials=n_trials,
        )
        if fitness_baseline is not None:
            ctx.extras["fitness_baseline"] = fitness_baseline

        selected: list[str] = []
        for name in (suites or vcfg.suites):
            if name not in SUITE_REGISTRY:
                log.info("validation: suite %r not available; skipping", name)
                continue
            suite_cfg = _suite_cfg(vcfg, name)
            if suite_cfg is not None and not getattr(suite_cfg, "enabled", True):
                continue
            selected.append(name)

        suite_objs = [SUITE_REGISTRY[name](ctx) for name in selected]
        plans: list[list] = []
        all_tasks: list = []
        for s in suite_objs:
            _tick(f"planning {s.name}")
            tasks = s.plan()
            plans.append(tasks)
            all_tasks.extend(tasks)

        _tick(f"executing {len(all_tasks)} evaluations")
        records = service.run(all_tasks) if all_tasks else []

        # Second wave: suites may plan follow-ups that depend on first-wave
        # results (e.g. 2-D surfaces around the most sensitive parameters).
        suite_records: list[list[EvalRecord]] = []
        pos = 0
        for tasks in plans:
            suite_records.append(records[pos:pos + len(tasks)])
            pos += len(tasks)
        followups = [s.plan_followup(recs)
                     for s, recs in zip(suite_objs, suite_records)]
        n_follow = sum(len(f) for f in followups)
        if n_follow:
            _tick(f"executing {n_follow} follow-up evaluations")
            follow_records = service.run([t for f in followups for t in f])
            pos = 0
            for i, f in enumerate(followups):
                suite_records[i] = suite_records[i] + follow_records[pos:pos + len(f)]
                pos += len(f)

        reports = []
        for s, recs in zip(suite_objs, suite_records):
            _tick(f"evaluating {s.name}")
            reports.append(s.evaluate(recs))

        final = fold(reports, vcfg.verdict)
        counters = service.counters
        report = ValidationReport(
            final=final,
            suites=reports,
            level=level,
            context={
                "symbols": list(service.symbols),
                "timeframe": timeframe,
                "calendar": calendar,
                "strategies": sorted(
                    name for name, params in (cfg.strategies or {}).items()
                    if (params or {}).get("enabled", True)),
                "period": [str(service.t_min), str(service.t_max)],
            },
            baseline=_baseline_snapshot(baseline),
            n_trials=n_trials,
            budget={
                "backtests_run": counters["backtests_run"],
                "cache_hits": counters["cache_hits"],
                "n_jobs": service.n_jobs,
                "level": level,
                "wall_s": round(time.perf_counter() - t0, 2),
            },
            elapsed_s=time.perf_counter() - t0,
        )
        return report
    finally:
        service.cleanup()


def _suite_cfg(vcfg, name: str):
    attr = {"execution": "execution_stress", "data": "data_stress"}.get(name, name)
    return getattr(vcfg, attr, None)


def build_fitness_baseline(cfg: EngineConfig, data: dict[str, pd.DataFrame],
                           timeframe: str, *, calendar: str = "crypto") -> dict:
    """Distilled fitness inputs for a comparison (``--baseline``) config: one
    plain backtest through its own kernel (1 evaluation, no suites)."""
    from breakq.shared.timeframes import bars_per_year

    service = ExecutionService(cfg, data, timeframe, calendar=calendar)
    try:
        rec = service.baseline()
        if not rec.ok:
            raise ValidationError(f"baseline config backtest failed: {rec.error}")
        return fitness_inputs(rec, float(bars_per_year(timeframe, calendar)))
    finally:
        service.cleanup()
