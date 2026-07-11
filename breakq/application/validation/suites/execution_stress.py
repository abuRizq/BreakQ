"""Suite 6 — execution: does the edge survive real frictions and size?

Friction stress: every execution-cost knob (slippage, commission, spreads,
impact coefficient, financing) is multiplied and the full pipeline re-run —
the edge must stay net-positive at ``survive_multiplier`` (default 2x) of the
assumed frictions.  Capacity: when the TCA model is enabled, a
``simulated_capital`` sweep traces the Sharpe-vs-AUM curve and estimates the
capital at which the edge halves.
"""
from __future__ import annotations

import math
import time

from ..kernel.tasks import TaskSpec
from .base import (
    FAIL,
    Gate,
    PASS,
    Suggestion,
    Suite,
    SuiteReport,
    WARN,
    clip01,
    fold_gates,
    skip_report,
)


class ExecutionStressSuite(Suite):
    name = "execution"
    critical = False

    def __init__(self, ctx):
        super().__init__(ctx)
        self._multipliers: list[float] = []
        self._capacity: list[float] = []

    def plan(self) -> list[TaskSpec]:
        ctx = self.ctx
        ecfg = ctx.vcfg.execution_stress
        window = ctx.service.baseline_task().window
        tasks: list[TaskSpec] = []
        self._multipliers = sorted(float(m) for m in ecfg.friction_multipliers)
        for m in self._multipliers:
            tasks.append(TaskSpec(task_id=f"{self.name}/friction/{m}",
                                  window=window, friction_scale=m))
        self._capacity = []
        if ctx.cfg.execution.tca.enabled and ctx.budget.capacity_points > 0:
            self._capacity = [float(c) for c in
                              ecfg.capacity_grid[:ctx.budget.capacity_points]]
            for cap in self._capacity:
                tasks.append(TaskSpec(task_id=f"{self.name}/capacity/{cap}",
                                      window=window, simulated_capital=cap))
        return tasks

    def evaluate(self, records) -> SuiteReport:
        t0 = time.perf_counter()
        ctx = self.ctx
        ecfg = ctx.vcfg.execution_stress
        base = ctx.baseline
        if not base.ok:
            return skip_report(self.name, f"baseline failed: {base.error}",
                               inconclusive=True)
        if not self._multipliers:
            return skip_report(self.name, "no friction multipliers configured")

        friction_recs = records[:len(self._multipliers)]
        capacity_recs = records[len(self._multipliers):]

        rows = []
        survives_at = 0.0
        for m, rec in zip(self._multipliers, friction_recs):
            alive = (rec.ok and rec.total_return > 0.0
                     and rec.profit_factor > 1.0)
            rows.append({"multiplier": m, "alive": alive,
                         "total_return": round(rec.total_return, 4),
                         "profit_factor": round(rec.profit_factor, 3),
                         "sharpe": round(rec.sharpe, 3),
                         "n_trades": rec.n_trades})
            if alive:
                survives_at = max(survives_at, m)

        target = float(ecfg.survive_multiplier)
        if survives_at >= target:
            verdict = PASS
        elif survives_at > 1.0:
            verdict = WARN
        else:
            verdict = FAIL
        gates = [Gate(
            key="friction_survival", verdict=verdict,
            value=survives_at, threshold=target, op=">=",
            message=(f"edge survives x{survives_at:g} frictions "
                     f"(required x{target:g})" if survives_at
                     else "edge dies at the smallest friction multiplier"),
            suggestion=None if verdict == PASS else Suggestion(
                "execution", "investigate", f"{self.name}/friction_survival",
                "The edge's margin over costs is thin — expect live slippage "
                "to consume it; favor fewer, larger-margin trades."),
        )]

        capacity_curve = []
        capacity_est = None
        if self._capacity:
            base_sharpe = base.sharpe
            for cap, rec in zip(self._capacity, capacity_recs):
                s = rec.sharpe if rec.ok else float("nan")
                capacity_curve.append({"capital": cap,
                                       "sharpe": round(s, 3) if math.isfinite(s) else None})
                if (capacity_est is None and math.isfinite(s)
                        and math.isfinite(base_sharpe) and base_sharpe > 0
                        and s < 0.5 * base_sharpe):
                    capacity_est = cap
            gates.append(Gate(
                key="capacity", verdict=PASS, value=None, threshold=None,
                op="diag",
                message=("Sharpe halves near "
                         f"{capacity_est:,.0f} simulated capital"
                         if capacity_est else
                         "Sharpe holds across the tested capacity grid")))

        # Score keyed to the survival multiplier reached: dying at the smallest
        # multiplier ~15, surviving the largest ~100.
        score = 15.0
        if survives_at > 0:
            score = 40.0 + 60.0 * clip01(
                (survives_at - 1.0) / max(max(self._multipliers) - 1.0, 1e-9))

        metrics = {
            "survives_multiplier": survives_at,
            "required_multiplier": target,
            "friction_rows": rows,
            "capacity_estimate": capacity_est,
        }
        reasons = [g.message for g in gates if g.verdict in (WARN, FAIL)]
        return SuiteReport(
            suite=self.name, verdict=fold_gates(gates), score=score,
            gates=gates, metrics=metrics,
            details={"capacity_curve": capacity_curve},
            reasons=reasons, elapsed_s=time.perf_counter() - t0,
        )
