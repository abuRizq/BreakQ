"""Suite 3 — overfit: is the result selection bias or path luck?

Three independent lines of evidence, all on the production pipeline:

- **Canonical CPCV**: N purged+embargoed contiguous blocks are each backtested
  once; every C(N, k) combination (WITHOUT replacement — the old stack's
  bootstrap top-up is gone) is concatenated chronologically into a synthetic
  trajectory.  The OOS *distribution* across paths must be profitable, not one
  lucky chronology.
- **Monte-Carlo permutation test** (Masters): the full pipeline re-runs on
  bar-permuted data (shared cross-symbol order, OHLC-consistent); the p-value
  is the fraction of permuted worlds that match the real result.  An edge that
  survives permutation was never about the temporal sequence — i.e. not an
  edge.
- **Random-entry null**: same exits/risk, seeded random entries count-matched
  per (symbol, direction).  The observed expectancy must clear the null's
  upper tail, or the entries carry no information.

Grid-mode gates (PBO / Reality Check / SPA) live in the grid runner; in
single-candidate mode they SKIP with an explicit message.
"""
from __future__ import annotations

import math
import time
from itertools import combinations

import numpy as np

from ..kernel.nulls import entry_counts_from_trades
from ..kernel.tasks import NullEntrySpec, TaskSpec, TransformSpec
from ..kernel.windows import equal_time_blocks
from ..stats.permutation import permutation_pvalue, trade_sequence_nulls
from ..stats.sharpe import per_bar_sharpe
from .base import (
    FAIL,
    Gate,
    PASS,
    SKIP,
    Suggestion,
    Suite,
    SuiteReport,
    WARN,
    banded_gate,
    clip01,
    fold_gates,
    skip_report,
)


class OverfitSuite(Suite):
    name = "overfit"
    critical = True

    def __init__(self, ctx):
        super().__init__(ctx)
        self._n_blocks = 0
        self._n_perm = 0
        self._n_null = 0

    # ── planning ─────────────────────────────────────────────────────────────
    def plan(self) -> list[TaskSpec]:
        ctx = self.ctx
        ocfg = ctx.vcfg.overfit
        tasks: list[TaskSpec] = []

        blocks = equal_time_blocks(ctx.service.t_min, ctx.service.t_max,
                                   ctx.budget.cpcv_blocks,
                                   embargo_frac=ocfg.embargo_frac)
        for b in blocks:
            tasks.append(TaskSpec(task_id=f"{self.name}/block/{b.index}",
                                  window=(str(b.start), str(b.end))))
        self._n_blocks = len(blocks)

        window = ctx.service.baseline_task().window
        self._n_perm = ctx.budget.permutations
        for i in range(self._n_perm):
            tasks.append(TaskSpec(
                task_id=f"{self.name}/perm/{i}",
                window=window,
                transform=TransformSpec.make(
                    "permute_bars", seed=ctx.seed_for(self.name, "perm", i))))

        counts = entry_counts_from_trades(ctx.baseline.trades)
        self._n_null = ctx.budget.random_entry if counts else 0
        for i in range(self._n_null):
            tasks.append(TaskSpec(
                task_id=f"{self.name}/null/{i}",
                window=window,
                null_entry=NullEntrySpec.make(
                    ctx.seed_for(self.name, "null", i), counts)))
        return tasks

    # ── evaluation ───────────────────────────────────────────────────────────
    def evaluate(self, records) -> SuiteReport:
        t0 = time.perf_counter()
        ctx = self.ctx
        ocfg = ctx.vcfg.overfit
        base = ctx.baseline
        if not base.ok:
            return skip_report(self.name, f"baseline failed: {base.error}",
                               inconclusive=True)

        block_recs = records[:self._n_blocks]
        perm_recs = records[self._n_blocks:self._n_blocks + self._n_perm]
        null_recs = records[self._n_blocks + self._n_perm:]

        gates: list[Gate] = []
        details: dict = {}
        components: list[tuple[float, float]] = []   # (weight, 0-1 component)

        # ── CPCV path distribution ────────────────────────────────────────────
        cpcv = self._cpcv(block_recs, ocfg)
        details["cpcv"] = {k: v for k, v in cpcv.items() if k != "path_sharpes"}
        details["path_sharpes"] = cpcv.get("path_sharpes", [])
        if cpcv["n_paths"] > 0:
            gates.append(banded_gate(
                "cpcv_profitable_fraction", cpcv["profitable_fraction"],
                pass_at=ocfg.min_profitable_fraction,
                warn_at=max(ocfg.min_profitable_fraction - 0.10, 0.5),
                suggestion=Suggestion(
                    "strategies", "investigate",
                    f"{self.name}/cpcv_profitable_fraction",
                    "Too many recombined histories lose money — the headline "
                    "depends on one chronological path."),
            ))
            gates.append(banded_gate(
                "cpcv_median_sharpe", cpcv["median_sharpe"],
                pass_at=ocfg.min_median_sharpe,
                warn_at=ocfg.min_median_sharpe * 0.5,
            ))
            gates.append(banded_gate(
                "cpcv_tail_drawdown", cpcv["p5_maxdd"],
                pass_at=-abs(ocfg.ruin_dd),
                suggestion=Suggestion(
                    "risk.risk_per_trade", "lower",
                    f"{self.name}/cpcv_tail_drawdown",
                    "The 5th-percentile path drawdown reaches ruin territory — "
                    "size down."),
            ))
            components.append((0.20, clip01(cpcv["profitable_fraction"])))
            components.append((0.15, clip01(
                cpcv["median_sharpe"] / max(2 * ocfg.min_median_sharpe, 1e-9))))
            components.append((0.10, 1.0 - clip01(
                abs(cpcv["p5_maxdd"]) / max(abs(ocfg.ruin_dd), 1e-9))))
        else:
            gates.append(Gate("cpcv", SKIP, None, None, "n/a",
                              "history too short for the configured block count"))

        # ── permutation test ─────────────────────────────────────────────────
        if perm_recs:
            perm_returns = [r.total_return for r in perm_recs if r.ok]
            observed = base.total_return
            p_perm = permutation_pvalue(observed, perm_returns,
                                        alternative="greater")
            perm_sharpes = [
                per_bar_sharpe(r.returns.astype(float)) for r in perm_recs
                if r.ok and r.returns is not None and r.returns.size > 10]
            details["permutation"] = {
                "observed_return": round(observed, 4),
                "p_value": round(p_perm, 5) if math.isfinite(p_perm) else None,
                "n_effective": len(perm_returns),
                "null_returns": [round(float(x), 4) for x in perm_returns],
            }
            gates.append(banded_gate(
                "permutation_p", p_perm, op="<=", pass_at=ocfg.perm_alpha_pass,
                warn_at=ocfg.perm_alpha_warn,
                suggestion=Suggestion(
                    "strategies", "investigate", f"{self.name}/permutation_p",
                    "Permuted (temporally destroyed) data reproduces the "
                    "result too often — the PnL is not sequence information."),
            ))
            components.append((0.30, clip01(1.0 - min(
                p_perm / max(ocfg.perm_alpha_warn * 2, 1e-9), 1.0))
                if math.isfinite(p_perm) else 0.0))
            _ = perm_sharpes  # kept for the tearsheet via details if needed
        else:
            gates.append(Gate("permutation_p", SKIP, None, None, "n/a",
                              "no permutation budget at this level"))

        # ── random-entry null ────────────────────────────────────────────────
        if null_recs:
            null_avg_rs = [r.metric("avg_r", float("nan")) for r in null_recs
                           if r.ok]
            null_avg_rs = [x for x in null_avg_rs if math.isfinite(x)]
            observed_r = base.metric("avg_r", float("nan"))
            if null_avg_rs and math.isfinite(observed_r):
                q = float(np.quantile(null_avg_rs, ocfg.null_quantile))
                p_null = permutation_pvalue(observed_r, null_avg_rs,
                                            alternative="greater")
                details["random_entry"] = {
                    "observed_avg_r": round(observed_r, 4),
                    "null_q": round(q, 4), "p_value": round(p_null, 5),
                    "n_effective": len(null_avg_rs),
                    "null_avg_rs": [round(float(x), 4) for x in null_avg_rs],
                }
                ok = observed_r > q
                gates.append(Gate(
                    key="random_entry_null",
                    verdict=PASS if ok else FAIL,
                    value=observed_r, threshold=round(q, 4), op=">",
                    message=(f"observed expectancy {observed_r:+.3f}R vs null "
                             f"p{int(ocfg.null_quantile * 100)} {q:+.3f}R"
                             + ("" if ok else " — entries carry no information "
                                "beyond the exit engine")),
                    suggestion=None if ok else Suggestion(
                        "strategies", "investigate",
                        f"{self.name}/random_entry_null",
                        "Random entries with the same exits match the "
                        "strategy — the entry logic adds nothing."),
                ))
                components.append((0.25, clip01(1.0 - min(p_null / 0.2, 1.0))))
            else:
                gates.append(Gate("random_entry_null", SKIP, None, None, "n/a",
                                  "null runs produced no usable expectancy"))
        else:
            gates.append(Gate("random_entry_null", SKIP, None, None, "n/a",
                              "no random-entry budget at this level"))

        # ── trade-order permutation (free) ───────────────────────────────────
        seq = trade_sequence_nulls(
            [t.pnl for t in (base.trades or [])],
            1000, np.random.default_rng(ctx.seed_for(self.name, "seq")))
        if seq.n_permutations:
            unlucky = (math.isfinite(seq.p_dd) and seq.p_dd < 0.05)
            gates.append(Gate(
                key="drawdown_ordering",
                verdict=WARN if unlucky else PASS,
                value=seq.p_dd if math.isfinite(seq.p_dd) else None,
                threshold=0.05, op=">=",
                message=(f"observed max-DD is worse than {1 - seq.p_dd:.0%} of "
                         f"trade reorderings" if unlucky else
                         "observed drawdown is consistent with ordering luck"),
            ))
            details["trade_sequence"] = {
                "observed_max_dd": round(seq.observed_max_dd, 2),
                "dd_percentiles": seq.dd_percentiles,
                "p_dd": round(seq.p_dd, 4) if math.isfinite(seq.p_dd) else None,
                "longest_streak": seq.observed_streak,
                "streak_p95": seq.streak_p95,
            }

        # Grid-mode statistics are not computable on a single candidate.
        gates.append(Gate(
            "pbo", SKIP, None, None, "n/a",
            "PBO / Reality Check / SPA need a candidate population — run with "
            "--grid to compute them"))

        # ── fold + score ─────────────────────────────────────────────────────
        judgeable = [g for g in gates if g.verdict != SKIP]
        if not judgeable:
            return skip_report(self.name,
                               "no overfit evidence computable at this level",
                               inconclusive=True)
        total_w = sum(w for w, _ in components)
        score = 100.0 * (sum(w * c for w, c in components) / total_w
                         if total_w > 0 else 0.0)

        metrics = {
            "cpcv_n_paths": cpcv["n_paths"],
            "cpcv_profitable_fraction": _rr(cpcv.get("profitable_fraction")),
            "cpcv_median_sharpe": _rr(cpcv.get("median_sharpe")),
            "cpcv_p5_maxdd": _rr(cpcv.get("p5_maxdd")),
            "cpcv_cvar5_maxdd": _rr(cpcv.get("cvar5_maxdd")),
            "permutation_p": (details.get("permutation") or {}).get("p_value"),
            "random_entry_p": (details.get("random_entry") or {}).get("p_value"),
            "dd_ordering_p": (details.get("trade_sequence") or {}).get("p_dd"),
            "n_permutations": self._n_perm,
            "n_null_runs": self._n_null,
        }
        reasons = [g.message for g in gates if g.verdict in (WARN, FAIL)]
        return SuiteReport(
            suite=self.name, verdict=fold_gates(judgeable), score=score,
            gates=gates, metrics=metrics, details=details, reasons=reasons,
            elapsed_s=time.perf_counter() - t0,
        )

    # ── CPCV internals ───────────────────────────────────────────────────────
    def _cpcv(self, block_recs, ocfg) -> dict:
        ctx = self.ctx
        ann = math.sqrt(ctx.bars_per_year)
        blocks = [(i, r.returns.astype(float)) for i, r in enumerate(block_recs)
                  if r.ok and r.returns is not None and r.returns.size > 5]
        n = len(blocks)
        k = max(1, min(ocfg.test_groups, n - 1)) if n > 1 else 0
        if n < 2 or k < 1:
            return {"n_paths": 0}

        combos = list(combinations(range(n), k))
        if len(combos) > ocfg.max_paths:
            rng = np.random.default_rng(ctx.seed_for(self.name, "cpcv_paths"))
            idx = rng.choice(len(combos), size=ocfg.max_paths, replace=False)
            combos = [combos[i] for i in sorted(idx)]

        sharpes = np.empty(len(combos))
        total_returns = np.empty(len(combos))
        maxdds = np.empty(len(combos))
        for i, combo in enumerate(combos):
            path = np.concatenate([blocks[j][1] for j in combo])
            sharpes[i] = per_bar_sharpe(path) * ann
            equity = np.cumprod(1.0 + path)
            total_returns[i] = equity[-1] - 1.0
            peak = np.maximum.accumulate(equity)
            maxdds[i] = float(np.min(equity / peak - 1.0))

        finite = np.isfinite(sharpes)
        sharpes, total_returns, maxdds = (sharpes[finite], total_returns[finite],
                                          maxdds[finite])
        if sharpes.size == 0:
            return {"n_paths": 0}
        p5 = float(np.percentile(maxdds, 5))
        tail = maxdds[maxdds <= p5]
        return {
            "n_paths": int(sharpes.size),
            "n_blocks": n,
            "test_groups": k,
            "profitable_fraction": float(np.mean(total_returns > 0.0)),
            "median_sharpe": float(np.median(sharpes)),
            "p5_maxdd": p5,
            "cvar5_maxdd": float(np.mean(tail)) if tail.size else p5,
            "path_sharpes": [round(float(s), 4) for s in sharpes],
        }


def _rr(x, nd: int = 4):
    if x is None:
        return None
    try:
        xf = float(x)
    except (TypeError, ValueError):
        return None
    return round(xf, nd) if math.isfinite(xf) else None
