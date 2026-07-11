"""Suite 1 — significance: is the edge statistically distinguishable from noise?

Zero extra backtests: every statistic reads the baseline.  The inference is
dependence-aware end-to-end — PSR/DSR gate on the HAC (Lo 2002) adjusted
standard error, the trade-expectancy test is Newey-West, and the CI on mean R
is a stationary bootstrap.  The DSR's trial count is the *effective* search
breadth (declared config value, optimizer-ledger count, grid size — whichever
is largest), so the multiple-testing haircut reflects what was actually tried.
"""
from __future__ import annotations

import math
import time

import numpy as np

from ..stats.inference import hac_mean_test, mean_ci_stationary
from ..stats.sharpe import (
    deflated_sharpe,
    min_track_record_length,
    probabilistic_sharpe,
    sharpe_inference,
)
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

# Fallback search breadth when nothing is declared, the optimizer ledger is
# empty and no grid is running: a conservative "some search happened" prior
# (searching exactly once is never true of a shipped config).
DEFAULT_TRIALS = 20


class SignificanceSuite(Suite):
    name = "significance"
    critical = True

    def evaluate(self, records) -> SuiteReport:
        t0 = time.perf_counter()
        ctx = self.ctx
        scfg = ctx.vcfg.significance
        base = ctx.baseline

        if not base.ok:
            return skip_report(self.name, f"baseline failed: {base.error}",
                               inconclusive=True)
        if base.n_trades < scfg.min_trades:
            return skip_report(
                self.name,
                f"only {base.n_trades} trades (< {scfg.min_trades}) — not judgeable",
                inconclusive=True,
            )

        returns = ctx.baseline_returns()
        n_trials = int(ctx.n_trials.get("effective") or DEFAULT_TRIALS)
        hac = bool(scfg.hac)

        inf = sharpe_inference(returns)
        psr_raw = probabilistic_sharpe(returns, scfg.sr_benchmark, hac=False)
        psr_hac = probabilistic_sharpe(returns, scfg.sr_benchmark, hac=True)
        psr_gating = psr_hac if hac else psr_raw
        dsr_res = deflated_sharpe(returns, n_trials, hac=hac)
        trl = min_track_record_length(returns, scfg.sr_benchmark,
                                      alpha=scfg.alpha, hac=hac)
        n_bars = returns.size

        r = base.r_multiples()
        r_test = hac_mean_test(r)
        rng = np.random.default_rng(ctx.seed_for(self.name, "mean_r_ci"))
        r_ci = mean_ci_stationary(r, ctx.budget.bootstrap, rng, alpha=scfg.alpha)

        gates = [
            banded_gate(
                "psr", psr_gating, pass_at=scfg.psr_pass, warn_at=scfg.psr_warn,
                suggestion=Suggestion(
                    "history", "widen", f"{self.name}/psr",
                    "PSR below floor: the track record is too short/noisy for "
                    "its Sharpe — extend history or reduce return variance "
                    "(tighter entry gates).",
                ),
            ),
            banded_gate(
                "dsr", dsr_res.dsr, pass_at=scfg.dsr_pass, warn_at=scfg.dsr_warn,
                suggestion=Suggestion(
                    "risk.min_score", "raise", f"{self.name}/dsr",
                    f"DSR below floor at n_trials={n_trials}: the edge does not "
                    "survive its own search breadth — strengthen selectivity or "
                    "reduce the searched configuration count.",
                ),
            ),
            banded_gate(
                "trade_expectancy_p", r_test.p_value, op="<=",
                pass_at=scfg.alpha, warn_at=min(2 * scfg.alpha, 0.99),
                suggestion=Suggestion(
                    "strategies", "investigate", f"{self.name}/trade_expectancy_p",
                    "Mean trade R is not significantly positive under a "
                    "serially-robust test — the per-trade edge may be noise.",
                ),
            ),
        ]
        # minTRL is advisory: the run not yet being long enough to *prove* the
        # Sharpe is a WARN, not a FAIL.
        if math.isfinite(trl):
            ok = trl <= n_bars
            gates.append(Gate(
                key="min_trl_bars", verdict=PASS if ok else WARN,
                value=float(n_bars), threshold=round(float(trl), 1), op=">=",
                message=f"minTRL {trl:,.0f} bars vs {n_bars:,} available" + (
                    "" if ok else " — track record shorter than the length "
                    "needed to certify this Sharpe at the configured alpha"),
            ))

        evidence = 1.0 - min(r_test.p_value, 1.0) if math.isfinite(r_test.p_value) else 0.0
        trl_component = 1.0 if (math.isfinite(trl) and trl <= n_bars) else 0.5
        score = 100.0 * (0.35 * clip01(dsr_res.dsr) + 0.35 * clip01(psr_gating)
                         + 0.20 * clip01(evidence) + 0.10 * trl_component)

        annualized = (inf.sharpe * math.sqrt(ctx.bars_per_year)
                      if math.isfinite(inf.sharpe) else float("nan"))
        metrics = {
            "sharpe_ann": _r(annualized),
            "sharpe_per_bar": _r(inf.sharpe, 6),
            "psr": _r(psr_raw), "psr_hac": _r(psr_hac),
            "dsr": _r(dsr_res.dsr), "sr_benchmark_max": _r(dsr_res.sr_benchmark, 6),
            "n_trials_effective": n_trials,
            "hac_variance_ratio": _r(inf.hac_ratio),
            "min_trl_bars": None if not math.isfinite(trl) else round(trl, 1),
            "n_bars": int(n_bars), "n_trades": int(base.n_trades),
            "mean_r": _r(r_test.mean), "trade_p_value": _r(r_test.p_value, 5),
            "mean_r_ci": [_r(r_ci.lo), _r(r_ci.hi)],
        }
        reasons = [g.message for g in gates if g.verdict in (WARN, FAIL)]
        return SuiteReport(
            suite=self.name, verdict=fold_gates(gates), score=score,
            gates=gates, metrics=metrics,
            details={"skew": inf.skew, "kurtosis": inf.kurtosis,
                     "se": inf.se, "se_hac": inf.se_hac,
                     "hac_lags": r_test.lags},
            reasons=reasons, elapsed_s=time.perf_counter() - t0,
        )


def _r(x: float, nd: int = 4):
    try:
        xf = float(x)
    except (TypeError, ValueError):
        return None
    return round(xf, nd) if math.isfinite(xf) else None
