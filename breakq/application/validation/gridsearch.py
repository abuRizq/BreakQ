"""Grid mode: search-level validation of a candidate POPULATION.

Where single-candidate mode asks "is this configuration real?", grid mode asks
the prior question: "is the SELECTION PROCESS trustworthy?"  It evaluates every
candidate over one shared purged block partition (M candidates x N blocks
backtests, one enrich pass, kernel-parallel), assembles the aligned per-bar
returns matrix, and computes the canonical data-snooping statistics:

- **CSCV-PBO** (Bailey et al.): probability that the IS-best candidate
  underperforms the OOS median;
- **White's Reality Check** and **Hansen's SPA**: does the best candidate beat
  the zero benchmark after accounting for the whole search?
- **BH-FDR**: how many candidates survive false-discovery control;
- **Romano-Wolf StepM** (deep level): exactly WHICH candidates are real.

Candidates are ranked by the *lower bound* of a stationary-bootstrap CI on
their annualized Sharpe — never by the point estimate that selection bias
inflates.  The grid size also feeds the DSR trial count of any subsequent
single-candidate run (via the optimizer ledger or ``--set``).
"""
from __future__ import annotations

import itertools
import logging
import math
import time

import numpy as np
import pandas as pd

from breakq.shared.config import EngineConfig

from .kernel.service import ExecutionService
from .kernel.tasks import TaskSpec
from .kernel.windows import equal_time_blocks
from .ledger import effective_trials, ledger_trial_count
from .report.model import ValidationReport
from .stats.bootstrap import stationary_bootstrap_stat
from .stats.multiple_testing import (
    benjamini_hochberg,
    candidate_pvalues,
    hansen_spa,
    romano_wolf_stepm,
    whites_reality_check,
)
from .stats.pbo import cscv_pbo
from .stats.sharpe import per_bar_sharpe
from .suites.base import FAIL, Gate, PASS, SKIP, WARN, SuiteReport, banded_gate, clip01, fold_gates
from .verdict import APPROVED, CERTIFIED, FinalVerdict, INCONCLUSIVE, PROVISIONAL, REJECTED

log = logging.getLogger("breakq.validation.grid")


def parse_grid_axes(axes: list[str]) -> list[dict[str, str]]:
    """``["a.b=1,2", "c.d=x,y"]`` -> cartesian candidate override maps."""
    parsed: list[tuple[str, list[str]]] = []
    for axis in axes:
        if "=" not in axis:
            raise ValueError(f"--grid expects KEY=v1,v2,..., got {axis!r}")
        key, _, raw = axis.partition("=")
        values = [v.strip() for v in raw.split(",") if v.strip()]
        if not values:
            raise ValueError(f"--grid axis {key!r} has no values")
        parsed.append((key.strip(), values))
    out = []
    for combo in itertools.product(*(vals for _, vals in parsed)):
        out.append({key: val for (key, _), val in zip(parsed, combo)})
    return out


def run_grid_validation(
    cfg: EngineConfig,
    data: dict[str, pd.DataFrame],
    timeframe: str,
    candidates: list[dict[str, str]],
    *,
    calendar: str = "crypto",
    level: str | None = None,
    progress=None,
) -> ValidationReport:
    t0 = time.perf_counter()
    vcfg = cfg.validation
    ocfg = vcfg.overfit
    level = (level or vcfg.level).strip().lower()
    budget = vcfg.budget(level)
    if len(candidates) < 2:
        raise ValueError("grid mode needs at least 2 candidates")

    def _tick(stage: str) -> None:
        if progress:
            progress(stage)

    service = ExecutionService(cfg, data, timeframe, calendar=calendar)
    try:
        blocks = equal_time_blocks(service.t_min, service.t_max,
                                   budget.cscv_splits,
                                   embargo_frac=ocfg.embargo_frac)
        _tick(f"executing {len(candidates)} candidates x {len(blocks)} blocks")
        tasks = []
        for ci, cand in enumerate(candidates):
            overrides = TaskSpec.overrides_from(cand)
            for b in blocks:
                tasks.append(TaskSpec(task_id=f"grid/{ci}/block/{b.index}",
                                      overrides=overrides,
                                      window=(str(b.start), str(b.end))))
        records = service.run(tasks)

        # ── aligned per-bar returns matrix ───────────────────────────────────
        _tick("assembling the returns matrix")
        n_blocks = len(blocks)
        per_cand_block: list[list[pd.Series]] = []
        usable = np.ones(len(candidates), dtype=bool)
        trade_counts = np.zeros(len(candidates), dtype=int)
        for ci in range(len(candidates)):
            row = []
            for bi in range(n_blocks):
                rec = records[ci * n_blocks + bi]
                if not rec.ok:
                    usable[ci] = False
                    break
                trade_counts[ci] += rec.n_trades
                row.append(rec.returns_series())
            per_cand_block.append(row)

        # Align every candidate on the intersection of block indexes so the
        # matrix rows are the same time axis (required by RC/SPA/PBO).
        shared_blocks: list[pd.Index] = []
        for bi in range(n_blocks):
            idx = None
            for ci in range(len(candidates)):
                if not usable[ci]:
                    continue
                s = per_cand_block[ci][bi]
                idx = s.index if idx is None else idx.intersection(s.index)
            shared_blocks.append(idx if idx is not None else pd.Index([]))

        rows = []
        kept: list[int] = []
        for ci in range(len(candidates)):
            if not usable[ci]:
                continue
            parts = [per_cand_block[ci][bi].reindex(shared_blocks[bi]).to_numpy()
                     for bi in range(n_blocks) if len(shared_blocks[bi])]
            row = np.concatenate(parts) if parts else np.empty(0)
            if row.size < 50 or not np.all(np.isfinite(row)):
                continue
            rows.append(row)
            kept.append(ci)
        if len(kept) < 2:
            raise ValueError("fewer than 2 candidates produced usable returns")
        perf = np.vstack(rows)                       # (M, T)
        m, t = perf.shape

        # ── search-level statistics ──────────────────────────────────────────
        _tick("search statistics (PBO / RC / SPA / FDR)")
        seed = vcfg.seed
        ann = math.sqrt(_bars_per_year(timeframe, calendar))

        pbo = cscv_pbo(perf, n_splits=min(budget.cscv_splits, max(t // 50, 2)),
                       rng=np.random.default_rng(seed))
        rc = whites_reality_check(perf, budget.bootstrap,
                                  np.random.default_rng(seed + 1))
        spa = hansen_spa(perf, budget.bootstrap, np.random.default_rng(seed + 1))
        pvals = candidate_pvalues(perf, budget.bootstrap,
                                  np.random.default_rng(seed + 2))
        fdr = benjamini_hochberg(pvals, alpha=ocfg.spa_alpha)
        stepm_rejected = None
        if level == "deep":
            stepm = romano_wolf_stepm(perf, budget.bootstrap,
                                      np.random.default_rng(seed + 3),
                                      alpha=ocfg.spa_alpha)
            stepm_rejected = [kept[i] for i in stepm.rejected]

        # ── per-candidate ranking by bootstrap CI lower bound ────────────────
        _tick("ranking candidates")
        cand_rows = []
        for row_i, ci in enumerate(kept):
            x = perf[row_i]
            # CI resamples are capped: the ranking needs a stable lower bound,
            # not the full CI budget the hypothesis tests use.
            dist = stationary_bootstrap_stat(
                x, lambda r: per_bar_sharpe(r) * ann,
                min(budget.bootstrap, 300),
                np.random.default_rng(seed + 100 + ci))
            finite = dist[np.isfinite(dist)]
            lo, hi = (np.percentile(finite, [5, 95]) if finite.size
                      else (float("nan"), float("nan")))
            cand_rows.append({
                "index": ci,
                "params": candidates[ci],
                "sharpe_ann": round(per_bar_sharpe(x) * ann, 4),
                "oos_sharpe_ci": [round(float(lo), 4), round(float(hi), 4)],
                "total_return": round(float(np.prod(1 + x) - 1.0), 4),
                "n_trades": int(trade_counts[ci]),
                "p_value": round(pvals[row_i], 5),
                "fdr_significant": row_i in fdr.rejected,
                "stepm_significant": (ci in stepm_rejected
                                      if stepm_rejected is not None else None),
            })
        cand_rows.sort(key=lambda r: (r["oos_sharpe_ci"][0]
                                      if math.isfinite(r["oos_sharpe_ci"][0])
                                      else -1e9), reverse=True)
        for rank, row in enumerate(cand_rows, start=1):
            row["rank"] = rank

        # ── search gates -> verdict ──────────────────────────────────────────
        gates = [
            banded_gate("pbo", pbo.pbo, op="<=", pass_at=ocfg.pbo_warn,
                        warn_at=ocfg.pbo_fail),
            banded_gate("rc_pvalue", rc.p_value, op="<=",
                        pass_at=ocfg.spa_alpha,
                        warn_at=min(2 * ocfg.spa_alpha, 0.99)),
            banded_gate("spa_pvalue", spa.p_value, op="<=",
                        pass_at=ocfg.spa_alpha,
                        warn_at=min(2 * ocfg.spa_alpha, 0.99)),
            Gate("fdr_survivors",
                 PASS if fdr.rejected else WARN,
                 float(len(fdr.rejected)), 1.0, ">=",
                 f"{len(fdr.rejected)}/{m} candidates survive BH-FDR at "
                 f"alpha={ocfg.spa_alpha}"),
        ]
        search = {
            "pbo": round(pbo.pbo, 4) if math.isfinite(pbo.pbo) else None,
            "pbo_combinations": pbo.n_combinations,
            "degradation_slope": (round(pbo.degradation_slope, 4)
                                  if math.isfinite(pbo.degradation_slope) else None),
            "prob_oos_loss": (round(pbo.prob_oos_loss, 4)
                              if math.isfinite(pbo.prob_oos_loss) else None),
            "rc_pvalue": round(rc.p_value, 5),
            "spa_pvalue": round(spa.p_value, 5),
            "fdr_survivors": len(fdr.rejected),
            "stepm_significant": stepm_rejected,
            "n_candidates": len(candidates),
            "n_usable": m,
            "n_blocks": n_blocks,
            "matrix_bars": t,
        }

        suite = SuiteReport(
            suite="search", verdict=fold_gates(gates),
            score=_search_score(pbo.pbo, rc.p_value, spa.p_value,
                                len(fdr.rejected), m),
            gates=gates, metrics=search,
            details={"lambda_distribution": [round(float(x), 4)
                                             for x in pbo.lambdas]},
            reasons=[g.message for g in gates if g.verdict in (WARN, FAIL)],
        )
        final = _grid_verdict(suite)

        counters = service.counters
        return ValidationReport(
            final=final,
            suites=[suite],
            level=level,
            mode="grid",
            context={
                "symbols": list(service.symbols),
                "timeframe": timeframe,
                "calendar": calendar,
                "strategies": sorted(
                    name for name, params in (cfg.strategies or {}).items()
                    if (params or {}).get("enabled", True)),
                "period": [str(service.t_min), str(service.t_max)],
            },
            baseline={},
            n_trials=effective_trials(vcfg.significance.n_trials,
                                      ledger_trial_count(cfg.paths.runs_dir),
                                      len(candidates)),
            budget={
                "backtests_run": counters["backtests_run"],
                "cache_hits": counters["cache_hits"],
                "n_jobs": service.n_jobs,
                "level": level,
                "wall_s": round(time.perf_counter() - t0, 2),
            },
            candidates=cand_rows,
            search=search,
            elapsed_s=time.perf_counter() - t0,
        )
    finally:
        service.cleanup()


def _search_score(pbo: float, rc_p: float, spa_p: float,
                  survivors: int, m: int) -> float:
    pbo_c = 1.0 - clip01(pbo if math.isfinite(pbo) else 1.0)
    rc_c = 1.0 - clip01(min(rc_p, 1.0)) if math.isfinite(rc_p) else 0.0
    spa_c = 1.0 - clip01(min(spa_p, 1.0)) if math.isfinite(spa_p) else 0.0
    surv_c = clip01(survivors / max(m * 0.2, 1.0))
    return 100.0 * (0.35 * pbo_c + 0.20 * rc_c + 0.25 * spa_c + 0.20 * surv_c)


def _grid_verdict(suite: SuiteReport) -> FinalVerdict:
    """Search-mode fold: the single search suite's gates band directly."""
    reasons = [f"search: {suite.verdict} ({suite.score:.0f})"] + suite.reasons
    if suite.verdict == FAIL:
        return FinalVerdict(REJECTED, min(suite.score, 49.0), reasons)
    if suite.verdict == SKIP:
        return FinalVerdict(INCONCLUSIVE, 0.0, reasons)
    if suite.verdict == WARN:
        return FinalVerdict(PROVISIONAL, min(suite.score, 79.0), reasons)
    if suite.score >= 80.0:
        return FinalVerdict(CERTIFIED, suite.score, reasons)
    return FinalVerdict(APPROVED, suite.score, reasons)


def _bars_per_year(timeframe: str, calendar: str) -> float:
    from breakq.shared.timeframes import bars_per_year

    return float(bars_per_year(timeframe, calendar))
