"""Suite 4 — parameter: plateau or lucky needle?

Sobol (quasi-Monte-Carlo) sampling over a relative box around every
explicitly-tuned numeric parameter — space-filling coverage instead of the old
32 uniform darts — plus per-parameter 1-D response curves and (deep level)
2-D response surfaces around the most sensitive pair.  Integer parameters are
sampled on the integer lattice of the box; a parameter whose box contains no
second lattice point is *excluded and reported*, never silently un-perturbed.
"""
from __future__ import annotations

import math
import time

import numpy as np

from ..kernel.tasks import TaskSpec
from ..kernel.worker import numeric_params
from .base import (
    FAIL,
    Gate,
    PASS,
    Suggestion,
    Suite,
    SuiteReport,
    WARN,
    banded_gate,
    clip01,
    fold_gates,
    skip_report,
)


def _fmt(value: float, is_int: bool) -> str:
    return str(int(round(value))) if is_int else repr(float(value))


class ParameterSuite(Suite):
    name = "parameter"
    critical = False

    def __init__(self, ctx):
        super().__init__(ctx)
        self._flat: list[tuple[str, str, float, bool]] = []   # (strat, key, value, is_int)
        self._unperturbable: list[str] = []
        self._joint_vectors: list[dict] = []
        self._curve_points: list[tuple[str, float]] = []      # (flat_key, value)
        self._pair_points: list[tuple[str, str, float, float]] = []
        self._n_joint = 0
        self._n_curve = 0

    # ── planning ─────────────────────────────────────────────────────────────
    def _box(self, value: float, is_int: bool) -> tuple[float, float] | list[int]:
        rel = self.ctx.vcfg.parameter.box_rel
        lo, hi = value * (1 - rel), value * (1 + rel)
        if lo > hi:
            lo, hi = hi, lo
        if not is_int:
            return (lo, hi)
        lattice = sorted({int(v) for v in range(math.ceil(lo), math.floor(hi) + 1)
                          if v >= 1})
        return lattice

    def plan(self) -> list[TaskSpec]:
        ctx = self.ctx
        pcfg = ctx.vcfg.parameter
        tuned = numeric_params(ctx.cfg.strategies, allow=pcfg.params or None,
                               off_sentinels=pcfg.off_sentinels)
        self._flat = []
        self._unperturbable = []
        boxes: list = []
        for strat, params in sorted(tuned.items()):
            for key, value in sorted(params.items()):
                is_int = isinstance(value, int) and not isinstance(value, bool)
                box = self._box(float(value), is_int)
                if is_int and len(box) < 2:
                    self._unperturbable.append(f"{strat}.{key}")
                    continue
                self._flat.append((strat, key, float(value), is_int))
                boxes.append(box)
        if not self._flat:
            return []

        d = len(self._flat)
        n = max(4, ctx.budget.param_samples)
        from scipy.stats import qmc

        sampler = qmc.Sobol(d=d, scramble=True,
                            seed=ctx.seed_for(self.name, "sobol"))
        # Sobol balance wants powers of two: draw the next power up, slice to n.
        unit = sampler.random_base2(max(1, math.ceil(math.log2(n))))[:n]

        tasks: list[TaskSpec] = []
        seen: set[tuple] = set()
        self._joint_vectors = []
        for row in unit:
            vector = {}
            sig = []
            for (strat, key, value, is_int), box, u in zip(self._flat, boxes, row):
                if is_int:
                    v = box[min(int(u * len(box)), len(box) - 1)]
                else:
                    v = box[0] + u * (box[1] - box[0])
                vector[f"strategies.{strat}.{key}"] = _fmt(v, is_int)
                sig.append(vector[f"strategies.{strat}.{key}"])
            sig = tuple(sig)
            if sig in seen:
                continue
            seen.add(sig)
            self._joint_vectors.append(vector)
            tasks.append(TaskSpec(
                task_id=f"{self.name}/joint/{len(self._joint_vectors) - 1}",
                overrides=TaskSpec.overrides_from(vector)))
        self._n_joint = len(tasks)

        # 1-D response curves.
        self._curve_points = []
        for (strat, key, value, is_int), box in zip(self._flat, boxes):
            flat_key = f"strategies.{strat}.{key}"
            if is_int:
                values = box if len(box) <= pcfg.grid_points_1d else [
                    box[int(round(i))] for i in
                    np.linspace(0, len(box) - 1, pcfg.grid_points_1d)]
                values = sorted(set(values))
            else:
                values = list(np.linspace(box[0], box[1], pcfg.grid_points_1d))
            for v in values:
                self._curve_points.append((flat_key, float(v)))
                tasks.append(TaskSpec(
                    task_id=f"{self.name}/curve/{flat_key}/{v}",
                    overrides=TaskSpec.overrides_from({flat_key: _fmt(v, is_int)})))
        self._n_curve = len(self._curve_points)
        return tasks

    def plan_followup(self, records) -> list[TaskSpec]:
        """Deep level: 2-D surfaces around the most sensitive parameter pairs."""
        ctx = self.ctx
        n_pairs = min(ctx.budget.param_grid_2d, ctx.vcfg.parameter.top_pairs_2d)
        if n_pairs <= 0 or len(self._flat) < 2:
            return []
        sens = self._sensitivities(records)
        ordered = sorted(sens, key=lambda k: -sens[k])
        pairs = []
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                pairs.append((ordered[i], ordered[j]))
        pairs = pairs[:n_pairs]

        by_key = {f"strategies.{s}.{k}": (s, k, v, ii)
                  for s, k, v, ii in self._flat}
        tasks: list[TaskSpec] = []
        self._pair_points = []
        for key_a, key_b in pairs:
            _, _, va, ia = by_key[key_a]
            _, _, vb, ib = by_key[key_b]
            grid_a = self._axis_values(va, ia)
            grid_b = self._axis_values(vb, ib)
            for a in grid_a:
                for b in grid_b:
                    self._pair_points.append((key_a, key_b, float(a), float(b)))
                    tasks.append(TaskSpec(
                        task_id=f"{self.name}/pair/{key_a}x{key_b}/{a}/{b}",
                        overrides=TaskSpec.overrides_from(
                            {key_a: _fmt(a, ia), key_b: _fmt(b, ib)})))
        return tasks

    def _axis_values(self, value: float, is_int: bool, points: int = 4) -> list:
        box = self._box(value, is_int)
        if is_int:
            if len(box) <= points:
                return list(box)
            return sorted({box[int(round(i))]
                           for i in np.linspace(0, len(box) - 1, points)})
        return list(np.linspace(box[0], box[1], points))

    # ── evaluation ───────────────────────────────────────────────────────────
    def _sensitivities(self, records) -> dict[str, float]:
        """Per-parameter 1-D sensitivity: worst fractional metric drop."""
        base_metric = self.ctx.baseline.sharpe
        curves = self._curves(records)
        out = {}
        for key, pts in curves.items():
            vals = [m for _, m in pts if math.isfinite(m)]
            if not vals or not math.isfinite(base_metric) or abs(base_metric) < 1e-9:
                out[key] = 0.0
                continue
            out[key] = (base_metric - min(vals)) / abs(base_metric)
        return out

    def _curves(self, records) -> dict[str, list[tuple[float, float]]]:
        curves: dict[str, list[tuple[float, float]]] = {}
        curve_records = records[self._n_joint:self._n_joint + self._n_curve]
        for (flat_key, value), rec in zip(self._curve_points, curve_records):
            metric = rec.sharpe if rec.ok else float("nan")
            curves.setdefault(flat_key, []).append((value, metric))
        return curves

    def evaluate(self, records) -> SuiteReport:
        t0 = time.perf_counter()
        ctx = self.ctx
        pcfg = ctx.vcfg.parameter
        if not self._flat:
            reason = ("no explicitly tuned numeric parameters to perturb"
                      if not self._unperturbable else
                      f"all tuned integer parameters un-perturbable within "
                      f"±{pcfg.box_rel:.0%}: {', '.join(self._unperturbable)}")
            return skip_report(self.name, reason)

        base = ctx.baseline
        joint = records[:self._n_joint]
        ok_joint = [r for r in joint if r.ok]
        sharpes = np.asarray([r.sharpe for r in ok_joint], dtype=float)
        profitable = np.asarray(
            [r.sharpe > pcfg.profit_sharpe_floor
             and r.profit_factor > pcfg.profit_pf_floor for r in ok_joint])
        n_broken = len(joint) - len(ok_joint)

        # Broken parameterizations count against the plateau.
        denom = max(len(joint), 1)
        profitable_fraction = float(profitable.sum()) / denom
        base_metric = base.sharpe
        plateau_ratio = (float(np.mean(sharpes)) / base_metric
                         if sharpes.size and math.isfinite(base_metric)
                         and abs(base_metric) > 1e-9 else float("nan"))
        med = float(np.median(sharpes)) if sharpes.size else float("nan")
        mad = (float(np.median(np.abs(sharpes - med))) * 1.4826
               if sharpes.size else float("nan"))
        robust_cv = (mad / abs(med) if math.isfinite(mad) and abs(med) > 1e-9
                     else float("inf"))

        sens = self._sensitivities(records)
        most_sensitive = max(sens, key=sens.get) if sens else None

        gates = [
            banded_gate(
                "profitable_fraction", profitable_fraction,
                pass_at=pcfg.profitable_fraction_floor,
                warn_at=max(pcfg.profitable_fraction_floor - 0.10, 0.0),
                suggestion=Suggestion(
                    most_sensitive or "strategies", "investigate",
                    f"{self.name}/profitable_fraction",
                    "Too many nearby parameterizations lose money — the tuned "
                    "point sits on a needle, not a plateau; re-center toward "
                    "the profitable neighborhood."),
            ),
            banded_gate(
                "plateau_ratio", plateau_ratio, pass_at=pcfg.plateau_floor,
                warn_at=max(pcfg.plateau_floor - 0.15, 0.0),
                suggestion=Suggestion(
                    most_sensitive or "strategies", "investigate",
                    f"{self.name}/plateau_ratio",
                    "The neighborhood mean is far below the tuned point — the "
                    "headline depends on exact parameter values."),
            ),
            banded_gate(
                "robust_cv", robust_cv, op="<=", pass_at=pcfg.max_robust_cv,
                warn_at=pcfg.max_robust_cv * 1.5,
                suggestion=Suggestion(
                    most_sensitive or "strategies", "investigate",
                    f"{self.name}/robust_cv",
                    "High dispersion across the parameter box — performance is "
                    "parameter-fragile."),
            ),
        ]

        curves = self._curves(records)
        pair_records = records[self._n_joint + self._n_curve:]
        surfaces = self._surfaces(pair_records)

        score = 100.0 * (
            0.5 * clip01(profitable_fraction / max(pcfg.profitable_fraction_floor, 1e-9) * 0.7)
            + 0.3 * clip01(plateau_ratio if math.isfinite(plateau_ratio) else 0.0)
            + 0.2 * (1.0 - clip01(robust_cv / max(pcfg.max_robust_cv * 2, 1e-9))))

        metrics = {
            "n_params": len(self._flat),
            "n_samples": len(joint),
            "n_broken": n_broken,
            "profitable_fraction": round(profitable_fraction, 4),
            "plateau_ratio": (round(plateau_ratio, 4)
                              if math.isfinite(plateau_ratio) else None),
            "robust_cv": (round(robust_cv, 4)
                          if math.isfinite(robust_cv) else None),
            "most_sensitive": most_sensitive,
            "sensitivities": {k: round(v, 4) for k, v in sens.items()},
            "unperturbable": self._unperturbable,
        }
        reasons = [g.message for g in gates if g.verdict in (WARN, FAIL)]
        if self._unperturbable:
            reasons.append("not perturbable within the box: "
                           + ", ".join(self._unperturbable))
        return SuiteReport(
            suite=self.name, verdict=fold_gates(gates), score=score,
            gates=gates, metrics=metrics,
            details={
                "curves": {k: [[v, (round(m, 4) if math.isfinite(m) else None)]
                               for v, m in pts] for k, pts in curves.items()},
                "surfaces": surfaces,
                "joint_sharpes": [round(float(s), 4) for s in sharpes],
            },
            reasons=reasons, elapsed_s=time.perf_counter() - t0,
        )

    def _surfaces(self, pair_records) -> dict:
        out: dict = {}
        for (key_a, key_b, a, b), rec in zip(self._pair_points, pair_records):
            name = f"{key_a} x {key_b}"
            cell = [a, b, round(rec.sharpe, 4) if rec.ok else None]
            out.setdefault(name, []).append(cell)
        return out
