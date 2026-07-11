"""Suite 2 — temporal: does the edge generalize forward through unseen time?

Walk-forward v2: purged rolling/anchored folds (the purge gap covers the
baseline's observed max holding period, so no trade straddles the IS/OOS
seam; indicator warm-up is handled by the kernel's context slicing).  Fold
evidence is judged with *paired* statistics — a Wilcoxon signed-rank on
per-fold IS vs OOS Sharpe — instead of the old unstable ratio-of-means WFE
(which is demoted to a shrunk diagnostic).  A regime breakdown (vol x trend)
flags edges that only exist in one market state.
"""
from __future__ import annotations

import math
import time

import numpy as np
import pandas as pd

from ..kernel.tasks import TaskSpec
from ..kernel.windows import walk_forward_folds, was_adapted
from ..stats.inference import paired_fold_test
from ..stats.regimes import label_regimes, regime_stats
from ..stats.sharpe import per_bar_sharpe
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


class TemporalSuite(Suite):
    name = "temporal"
    critical = True

    def __init__(self, ctx):
        super().__init__(ctx)
        self._folds = []

    # ── planning ─────────────────────────────────────────────────────────────
    def _purge(self) -> pd.Timedelta:
        tcfg = self.ctx.vcfg.temporal
        if tcfg.purge_bars > 0:
            from breakq.shared.timeframes import tf_seconds

            return pd.Timedelta(seconds=tcfg.purge_bars
                                * tf_seconds(self.ctx.timeframe))
        # Auto: the longest observed holding period of the baseline (+1 bar),
        # so an open trade can never span the IS/OOS seam.
        longest = pd.Timedelta(0)
        for t in self.ctx.baseline.trades or ():
            try:
                held = pd.Timestamp(t.exit_time) - pd.Timestamp(t.entry_time)
            except (ValueError, TypeError):
                continue
            longest = max(longest, held)
        from breakq.shared.timeframes import tf_seconds

        return longest + pd.Timedelta(seconds=tf_seconds(self.ctx.timeframe))

    def plan(self) -> list[TaskSpec]:
        ctx = self.ctx
        tcfg = ctx.vcfg.temporal
        folds = walk_forward_folds(
            ctx.service.t_min, ctx.service.t_max,
            train_months=tcfg.train_months, test_months=tcfg.test_months,
            step_months=tcfg.step_months, scheme=tcfg.scheme,
            purge=self._purge(),
        )
        # Budget caps the fold count; keep the most recent folds (deployment-
        # weighted evidence).
        if len(folds) > ctx.budget.wf_folds:
            folds = folds[-ctx.budget.wf_folds:]
        self._folds = folds
        tasks: list[TaskSpec] = []
        for i, f in enumerate(folds):
            tasks.append(TaskSpec(task_id=f"{self.name}/is/{i}",
                                  window=(str(f.train_start), str(f.train_end))))
            tasks.append(TaskSpec(task_id=f"{self.name}/oos/{i}",
                                  window=(str(f.test_start), str(f.test_end))))
        return tasks

    # ── evaluation ───────────────────────────────────────────────────────────
    def evaluate(self, records) -> SuiteReport:
        t0 = time.perf_counter()
        ctx = self.ctx
        tcfg = ctx.vcfg.temporal
        if not self._folds:
            return skip_report(self.name, "history too short for any fold",
                               inconclusive=True)

        ann = math.sqrt(ctx.bars_per_year)
        folds_out = []
        is_sharpes, oos_sharpes = [], []
        oos_returns, oos_avg_rs = [], []
        for i, fold in enumerate(self._folds):
            is_rec, oos_rec = records[2 * i], records[2 * i + 1]
            usable = (is_rec.ok and oos_rec.ok
                      and oos_rec.n_trades >= tcfg.min_oos_trades)
            row = {
                "fold": i,
                "train": [str(fold.train_start), str(fold.train_end)],
                "test": [str(fold.test_start), str(fold.test_end)],
                "usable": usable,
                "is_trades": is_rec.n_trades, "oos_trades": oos_rec.n_trades,
            }
            if usable:
                sr_is = per_bar_sharpe(is_rec.returns.astype(float)) * ann
                sr_oos = per_bar_sharpe(oos_rec.returns.astype(float)) * ann
                if math.isfinite(sr_is) and math.isfinite(sr_oos):
                    is_sharpes.append(sr_is)
                    oos_sharpes.append(sr_oos)
                    oos_returns.append(oos_rec.total_return)
                    oos_avg_rs.append(oos_rec.metric("avg_r", 0.0))
                    row.update(is_sharpe=round(sr_is, 3),
                               oos_sharpe=round(sr_oos, 3),
                               oos_return=round(oos_rec.total_return, 4))
                else:
                    row["usable"] = False
            folds_out.append(row)

        usable_n = len(oos_sharpes)
        if usable_n < tcfg.min_usable_folds:
            return skip_report(
                self.name,
                f"only {usable_n} usable folds (< {tcfg.min_usable_folds})",
                inconclusive=True,
            )

        mean_is = float(np.mean(is_sharpes))
        mean_oos = float(np.mean(oos_sharpes))
        positive_fraction = float(np.mean(np.asarray(oos_returns) > 0.0))
        paired = paired_fold_test(is_sharpes, oos_sharpes)

        gates = [
            banded_gate(
                "oos_sharpe", mean_oos, pass_at=tcfg.oos_sharpe_floor,
                suggestion=Suggestion(
                    "strategies", "investigate", f"{self.name}/oos_sharpe",
                    "Mean out-of-sample Sharpe collapsed — the edge does not "
                    "hold on unseen time; move parameters toward defaults or "
                    "re-examine the entry mechanism."),
            ),
            banded_gate(
                "oos_positive_fraction", positive_fraction,
                pass_at=tcfg.min_positive_fraction,
                warn_at=max(tcfg.min_positive_fraction - 0.10, 0.0),
                suggestion=Suggestion(
                    "risk.min_score", "raise", f"{self.name}/oos_positive_fraction",
                    "Too few OOS folds are net-positive — the edge is episodic; "
                    "tighten selectivity so weak periods trade less."),
            ),
        ]
        # Paired degradation: significant AND material -> WARN.
        degraded = (math.isfinite(paired.wilcoxon_p)
                    and paired.wilcoxon_p < tcfg.paired_alpha
                    and paired.median_delta < tcfg.paired_delta_warn)
        gates.append(Gate(
            key="paired_degradation",
            verdict=WARN if degraded else PASS,
            value=paired.median_delta if math.isfinite(paired.median_delta) else None,
            threshold=tcfg.paired_delta_warn, op=">=",
            message=(f"median IS->OOS Sharpe delta {paired.median_delta:+.2f} "
                     f"(Wilcoxon p={paired.wilcoxon_p:.3f})"
                     + (" — significant material degradation" if degraded else "")),
            suggestion=Suggestion(
                "strategies", "investigate", f"{self.name}/paired_degradation",
                "In-sample performance systematically exceeds out-of-sample — "
                "reduce tuned-parameter count or widen the training span.",
            ) if degraded else None,
        ))

        # Regime breakdown (descriptive gate on the baseline path).
        regimes = self._regimes()
        for label, stat in regimes.items():
            if stat["share"] >= tcfg.regime_min_share and math.isfinite(stat["sharpe_ann"]):
                if stat["sharpe_ann"] < tcfg.regime_warn_sharpe:
                    gates.append(Gate(
                        key=f"regime_{label}", verdict=WARN,
                        value=stat["sharpe_ann"], threshold=tcfg.regime_warn_sharpe,
                        op=">=",
                        message=(f"edge is negative in the {label} regime "
                                 f"({stat['share']:.0%} of history, "
                                 f"Sharpe {stat['sharpe_ann']:.2f})")))

        wfe_diag = (mean_oos / mean_is) if mean_is >= 0.2 else None
        paired_evidence = 1.0 if paired.median_delta >= 0 else clip01(
            1.0 - min(abs(paired.median_delta), 2.0) / 2.0)
        score = 100.0 * (0.45 * clip01(mean_oos / 2.0)
                         + 0.35 * clip01(positive_fraction)
                         + 0.20 * paired_evidence)

        metrics = {
            "mean_is": round(mean_is, 4), "mean_oos": round(mean_oos, 4),
            "oos_positive_fraction": round(positive_fraction, 4),
            "usable_folds": usable_n, "planned_folds": len(self._folds),
            "median_delta": (round(paired.median_delta, 4)
                             if math.isfinite(paired.median_delta) else None),
            "wilcoxon_p": (round(paired.wilcoxon_p, 5)
                           if math.isfinite(paired.wilcoxon_p) else None),
            "mean_oos_expectancy": round(float(np.mean(oos_avg_rs)), 4),
            "wfe_diagnostic": round(wfe_diag, 3) if wfe_diag is not None else None,
            "adapted": was_adapted(tcfg.train_months, tcfg.test_months,
                                   ctx.service.t_min, ctx.service.t_max),
            "regimes": regimes,
        }
        reasons = [g.message for g in gates if g.verdict in (WARN, FAIL)]
        return SuiteReport(
            suite=self.name, verdict=fold_gates(gates), score=score,
            gates=gates, metrics=metrics, details={"folds": folds_out},
            reasons=reasons, elapsed_s=time.perf_counter() - t0,
        )

    def _regimes(self) -> dict:
        ctx = self.ctx
        ann = math.sqrt(ctx.bars_per_year)
        labels = label_regimes(ctx.service.enriched)
        stats = regime_stats(ctx.baseline.returns_series(), labels)
        return {
            s.label: {
                "share": round(s.share, 3),
                "sharpe_ann": (round(s.sharpe * ann, 3)
                               if math.isfinite(s.sharpe) else float("nan")),
                "n_bars": s.n_bars,
            }
            for s in stats
        }
