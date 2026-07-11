"""Suite 5 — asset: is the edge one lucky market?

Leave-one-out re-runs per symbol (the book must survive every drop), a
Herfindahl concentration gate that actually gates (the old stack computed HHI
and ignored it), per-symbol contribution CIs from a free trade bootstrap, and
seeded leave-k-out re-runs at the deep level.
"""
from __future__ import annotations

import time

import numpy as np

from ..kernel.tasks import TaskSpec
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
from .fitness import profit_concentration


class AssetSuite(Suite):
    name = "asset"
    critical = False

    def __init__(self, ctx):
        super().__init__(ctx)
        self._drops: list[tuple] = []      # (label, dropped_symbols)

    def plan(self) -> list[TaskSpec]:
        ctx = self.ctx
        symbols = ctx.service.symbols
        if len(symbols) < 3:
            return []
        window = ctx.service.baseline_task().window
        tasks: list[TaskSpec] = []
        self._drops = []
        for sym in symbols:
            rest = tuple(s for s in symbols if s != sym)
            self._drops.append((sym, (sym,)))
            tasks.append(TaskSpec(task_id=f"{self.name}/loo/{sym}",
                                  symbols=rest, window=window))
        k = ctx.vcfg.asset.leave_k
        n_pairs = ctx.budget.leave_two_out
        if n_pairs > 0 and len(symbols) > k + 1:
            rng = np.random.default_rng(ctx.seed_for(self.name, "leave_k"))
            seen = set()
            attempts = 0
            while len(seen) < n_pairs and attempts < n_pairs * 20:
                attempts += 1
                pick = tuple(sorted(rng.choice(len(symbols), size=k, replace=False)))
                if pick in seen:
                    continue
                seen.add(pick)
                dropped = tuple(symbols[i] for i in pick)
                rest = tuple(s for s in symbols if s not in dropped)
                label = "+".join(dropped)
                self._drops.append((label, dropped))
                tasks.append(TaskSpec(task_id=f"{self.name}/lko/{label}",
                                      symbols=rest, window=window))
        return tasks

    def evaluate(self, records) -> SuiteReport:
        t0 = time.perf_counter()
        ctx = self.ctx
        acfg = ctx.vcfg.asset
        base = ctx.baseline
        if len(ctx.service.symbols) < 3:
            return skip_report(self.name,
                               "universe too small for asset isolation (< 3 symbols)")
        if not base.ok:
            return skip_report(self.name, f"baseline failed: {base.error}",
                               inconclusive=True)

        hhi, top_share, top_symbol, _ = profit_concentration(base.trades)

        drops_out = []
        broke: list[str] = []
        survived = 0
        loo_total = 0
        for (label, dropped), rec in zip(self._drops, records):
            is_pair = len(dropped) > 1
            ok = (rec.ok and rec.total_return > 0
                  and rec.profit_factor >= acfg.min_remaining_pf)
            row = {"dropped": list(dropped), "ok": ok,
                   "remaining_return": round(rec.total_return, 4),
                   "remaining_pf": round(rec.profit_factor, 3),
                   "remaining_trades": rec.n_trades}
            drops_out.append(row)
            if not is_pair:
                loo_total += 1
                if ok:
                    survived += 1
                elif acfg.require_profitable_without_any:
                    broke.append(label)

        gates = [
            Gate(
                key="single_point_of_failure",
                verdict=FAIL if broke else PASS,
                value=float(len(broke)), threshold=0.0, op="<=",
                message=("book breaks without " + ", ".join(broke)
                         if broke else "book survives every single-asset drop"),
                suggestion=Suggestion(
                    "scan.symbols", "widen", f"{self.name}/single_point_of_failure",
                    "The alpha is hijacked by one asset — broaden the universe "
                    "or cap that symbol's weight.") if broke else None,
            ),
            banded_gate(
                "top_pnl_share", top_share, op="<=", pass_at=acfg.max_pnl_share,
                warn_at=min(acfg.max_pnl_share + 0.15, 1.0),
                suggestion=Suggestion(
                    "scan.symbols", "widen", f"{self.name}/top_pnl_share",
                    f"{top_symbol or 'one asset'} owns too much of the positive "
                    "PnL — the edge is concentration-fragile."),
            ),
            banded_gate(
                "concentration_hhi", hhi, op="<=", pass_at=acfg.hhi_warn,
                warn_at=acfg.hhi_fail,
                suggestion=Suggestion(
                    "scan.symbols", "widen", f"{self.name}/concentration_hhi",
                    "Positive-PnL Herfindahl too high — diversify the universe."),
            ),
        ]
        pair_rows = [r for r in drops_out if len(r["dropped"]) > 1]
        if pair_rows:
            bad_pairs = [r for r in pair_rows if not r["ok"]]
            gates.append(Gate(
                key="leave_k_out",
                verdict=WARN if bad_pairs else PASS,
                value=float(len(bad_pairs)), threshold=0.0, op="<=",
                message=(f"{len(bad_pairs)}/{len(pair_rows)} leave-"
                         f"{acfg.leave_k}-out drops break the book"
                         if bad_pairs else
                         f"book survives all {len(pair_rows)} leave-"
                         f"{acfg.leave_k}-out drops")))

        contrib = self._contribution_cis()
        survive_rate = survived / loo_total if loo_total else 0.0
        score = 100.0 * (0.5 * survive_rate
                         + 0.3 * (1.0 - clip01(hhi / max(acfg.hhi_fail, 1e-9)))
                         + 0.2 * (1.0 - clip01(top_share / max(acfg.max_pnl_share, 1e-9))))

        metrics = {
            "survive_rate": round(survive_rate, 4),
            "concentration_hhi": round(hhi, 4),
            "top_pnl_share": round(top_share, 4),
            "top_symbol": top_symbol,
            "broke_when_dropped": broke,
            "n_symbols": len(ctx.service.symbols),
        }
        reasons = [g.message for g in gates if g.verdict in (WARN, FAIL)]
        return SuiteReport(
            suite=self.name, verdict=fold_gates(gates), score=score,
            gates=gates, metrics=metrics,
            details={"drops": drops_out, "contribution_ci": contrib},
            reasons=reasons, elapsed_s=time.perf_counter() - t0,
        )

    def _contribution_cis(self, n_boot: int = 400) -> dict:
        """Bootstrap CI of each symbol's share of total PnL (free, trade-level)."""
        trades = self.ctx.baseline.trades or []
        if len(trades) < 10:
            return {}
        pnls = np.asarray([t.pnl for t in trades])
        symbols = np.asarray([t.symbol for t in trades])
        uniq = sorted(set(symbols))
        rng = np.random.default_rng(self.ctx.seed_for(self.name, "contrib_ci"))
        n = len(trades)
        shares = {s: [] for s in uniq}
        for _ in range(n_boot):
            idx = rng.integers(0, n, size=n)
            p, s = pnls[idx], symbols[idx]
            total = np.abs(p).sum()
            if total <= 0:
                continue
            for sym in uniq:
                shares[sym].append(float(p[s == sym].sum() / total))
        return {
            sym: {"p5": round(float(np.percentile(v, 5)), 4),
                  "p50": round(float(np.percentile(v, 50)), 4),
                  "p95": round(float(np.percentile(v, 95)), 4)}
            for sym, v in shares.items() if v
        }
