"""Suite 7 — data: does the edge survive imperfect data?

Seeded OHLC noise infusion (within each bar's true range), random bar drops
and a single-symbol outage — each a full-pipeline re-run on transformed data.
An edge that evaporates under sub-tick noise was reading exact price levels
that no live feed will reproduce.
"""
from __future__ import annotations

import math
import time

import numpy as np

from ..kernel.tasks import TaskSpec, TransformSpec
from ..stats.sharpe import per_bar_sharpe
from .base import (
    Suggestion,
    Suite,
    SuiteReport,
    WARN,
    FAIL,
    banded_gate,
    clip01,
    fold_gates,
    skip_report,
)


class DataStressSuite(Suite):
    name = "data"
    critical = False

    def __init__(self, ctx):
        super().__init__(ctx)
        self._kinds: list[str] = []

    def plan(self) -> list[TaskSpec]:
        ctx = self.ctx
        dcfg = ctx.vcfg.data_stress
        window = ctx.service.baseline_task().window
        tasks: list[TaskSpec] = []
        self._kinds = []

        for i in range(ctx.budget.noise_seeds):
            tasks.append(TaskSpec(
                task_id=f"{self.name}/noise/{i}", window=window,
                transform=TransformSpec.make(
                    "noise", seed=ctx.seed_for(self.name, "noise", i),
                    noise_frac=dcfg.noise_frac)))
            self._kinds.append("noise")
        for i in range(ctx.budget.drop_seeds):
            tasks.append(TaskSpec(
                task_id=f"{self.name}/drop/{i}", window=window,
                transform=TransformSpec.make(
                    "drop_bars", seed=ctx.seed_for(self.name, "drop", i),
                    drop_frac=dcfg.drop_frac)))
            self._kinds.append("drop")
        for i in range(ctx.budget.outage_runs):
            tasks.append(TaskSpec(
                task_id=f"{self.name}/outage/{i}", window=window,
                transform=TransformSpec.make(
                    "symbol_outage", seed=ctx.seed_for(self.name, "outage", i),
                    outage_frac=dcfg.outage_frac)))
            self._kinds.append("outage")
        return tasks

    def evaluate(self, records) -> SuiteReport:
        t0 = time.perf_counter()
        ctx = self.ctx
        dcfg = ctx.vcfg.data_stress
        base = ctx.baseline
        if not records:
            return skip_report(self.name, "no data-stress budget at this level")
        if not base.ok:
            return skip_report(self.name, f"baseline failed: {base.error}",
                               inconclusive=True)

        ann = math.sqrt(ctx.bars_per_year)
        base_sharpe = per_bar_sharpe(ctx.baseline_returns()) * ann
        if not math.isfinite(base_sharpe) or base_sharpe <= 0:
            return skip_report(self.name,
                               "baseline Sharpe non-positive — retention undefined")

        by_kind: dict[str, list[float]] = {}
        for kind, rec in zip(self._kinds, records):
            s = (per_bar_sharpe(rec.returns.astype(float)) * ann
                 if rec.ok and rec.returns is not None else float("nan"))
            by_kind.setdefault(kind, []).append(s)

        all_ratios = []
        per_kind = {}
        for kind, sharpes in by_kind.items():
            finite = [s for s in sharpes if math.isfinite(s)]
            ratios = [s / base_sharpe for s in finite]
            all_ratios.extend(ratios)
            per_kind[kind] = {
                "n": len(sharpes),
                "median_sharpe": (round(float(np.median(finite)), 3)
                                  if finite else None),
                "median_retention": (round(float(np.median(ratios)), 3)
                                     if ratios else None),
            }
        if not all_ratios:
            return skip_report(self.name, "no stressed run produced a Sharpe",
                               inconclusive=True)

        retention = float(np.median(all_ratios))
        gates = [banded_gate(
            "sharpe_retention", retention,
            pass_at=dcfg.min_sharpe_retention_pass,
            warn_at=dcfg.min_sharpe_retention_warn,
            suggestion=Suggestion(
                "strategies", "investigate", f"{self.name}/sharpe_retention",
                "The edge decays sharply under data imperfections — it is "
                "reading price precision a live feed will not deliver."),
        )]
        score = 100.0 * clip01(retention)
        metrics = {
            "median_retention": round(retention, 4),
            "baseline_sharpe": round(base_sharpe, 3),
            "per_kind": per_kind,
        }
        reasons = [g.message for g in gates if g.verdict in (WARN, FAIL)]
        return SuiteReport(
            suite=self.name, verdict=fold_gates(gates), score=score,
            gates=gates, metrics=metrics,
            details={"ratios": [round(r, 4) for r in all_ratios]},
            reasons=reasons, elapsed_s=time.perf_counter() - t0,
        )
