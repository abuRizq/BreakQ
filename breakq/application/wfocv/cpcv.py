"""Engine 3 — Combinatorial Purged Cross-Validation (the Path Simulator).

A single chronological backtest is *one* draw from the space of histories that
could have happened.  If a strategy's edge is real it should survive being run
over many alternative orderings and selections of the same real market blocks;
if the edge lived in one lucky sequence, recombination destroys it.

This engine partitions real history into ``n_groups`` contiguous, purged/
embargoed blocks, backtests **each block once** on real data (the only place
prices are touched — never fabricated), and then assembles a large family of
synthetic trajectories by combining those real OOS blocks:

    * combinatorial paths — every C(N, k) choice of ``test_groups`` blocks,
      concatenated in chronological order (the rigorous CPCV core);
    * block-bootstrap paths — if the combinatorial count is below ``target_paths``,
      seeded draws of k blocks (with replacement, re-ordered) top the family up to
      the target, explicitly stress-testing path-ordering dependence.

The result is a **distribution** of out-of-sample Sharpe and Max-Drawdown across
hundreds-to-thousands of histories derived from one real dataset.  The verdict
turns on the *median* path Sharpe, the *fraction* of profitable paths, and the
*tail* (5th-percentile) drawdown — proving the alpha is path-robust, not the
property of one chronological accident.
"""
from __future__ import annotations

import itertools
import logging
import math

import numpy as np

from breakq.shared.config import WFOCVCPCVConfig
from .harness import WFOCVHarness
from .result import FAIL, PASS, WARN, EngineReport, skip_report
from .stats import path_metrics, percentile_summary
from .windows import embargo_end, equal_time_blocks

log = logging.getLogger(__name__)

ENGINE = "Combinatorial Purged CV"
KEY = "cpcv"


def _block_returns(eval_result) -> np.ndarray:
    eq = eval_result.equity
    if eq is None or len(eq) < 2:
        return np.array([], dtype=float)
    return eq.pct_change().dropna().to_numpy(dtype=float)


class CombinatorialPurgedCV:
    def __init__(self, cfg: WFOCVCPCVConfig, seed: int = 7):
        self.cfg = cfg
        self.rng = np.random.default_rng(seed)

    def run(self, harness: WFOCVHarness) -> EngineReport:
        c = self.cfg
        if not c.enabled:
            return skip_report(ENGINE, KEY, "disabled in config")

        n_groups, k = self._fit_groups(harness)
        if n_groups < 2 or k < 1:
            return skip_report(ENGINE, KEY, "history too short to form >=2 purged blocks")

        # ── backtest each real block once ──────────────────────────────
        blocks = equal_time_blocks(harness.t_min, harness.t_max, n_groups)
        block_returns: list = []
        block_r_mult: list = []
        block_meta: list = []
        for i, (start, end) in enumerate(blocks):
            emb_end = embargo_end(start, end, c.embargo_frac, c.purge_bars, harness.timeframe)
            res = harness.evaluate(start=start, end=emb_end, label=f"block{i}")
            block_returns.append(_block_returns(res))
            block_r_mult.append(np.array([t.r_multiple for t in res.trades], dtype=float))
            block_meta.append({
                "block": i, "window": [str(start), str(emb_end)],
                "trades": res.n_trades, "return": round(res.total_return, 4),
                "sharpe": round(res.sharpe, 4),
            })

        # ── assemble the synthetic-path family ─────────────────────────
        combos = self._combinations(n_groups, k)
        paths: list = []
        for combo in combos:
            paths.append(self._path(combo, block_returns, block_r_mult, harness.bars_per_year, "combo"))
        n_combo = len(paths)
        n_boot = 0
        while len(paths) < min(c.target_paths, c.max_paths):
            draw = tuple(int(x) for x in self.rng.integers(0, n_groups, size=k))
            paths.append(self._path(draw, block_returns, block_r_mult, harness.bars_per_year, "boot"))
            n_boot += 1

        # ── distribution statistics ────────────────────────────────────
        sharpes = np.array([p["sharpe"] for p in paths], dtype=float)
        maxdds = np.array([p["max_drawdown"] for p in paths], dtype=float)
        rets = np.array([p["total_return"] for p in paths], dtype=float)

        median_sharpe = float(np.median(sharpes))
        profitable_fraction = float(np.mean(rets > 0))
        sharpe_positive_fraction = float(np.mean(sharpes > 0))
        p5_maxdd = float(np.percentile(maxdds, 5))
        worst = maxdds[maxdds <= p5_maxdd]
        cvar_maxdd = float(worst.mean()) if len(worst) else p5_maxdd

        reasons: list = []
        ruin = p5_maxdd < -abs(c.drawdown_ruin)
        if median_sharpe <= 0 or profitable_fraction < 0.5:
            verdict = FAIL
            reasons.append(f"path-dependent alpha: median path Sharpe {median_sharpe:.2f}, only "
                           f"{profitable_fraction*100:.0f}% of {len(paths)} synthetic paths profitable "
                           f"- the edge does not survive recombination")
        elif ruin:
            verdict = FAIL
            reasons.append(f"tail-risk ruin: 5th-percentile path Max-DD {p5_maxdd*100:.0f}% worse "
                           f"than -{abs(c.drawdown_ruin)*100:.0f}% - adverse orderings are unsurvivable")
        elif median_sharpe < c.min_median_sharpe or profitable_fraction < c.min_profitable_fraction:
            verdict = WARN
            reasons.append(f"borderline robustness: median Sharpe {median_sharpe:.2f} "
                           f"(floor {c.min_median_sharpe:.2f}), {profitable_fraction*100:.0f}% "
                           f"of paths profitable (floor {c.min_profitable_fraction*100:.0f}%)")
        else:
            verdict = PASS
            reasons.append(f"path-robust: across {len(paths)} synthetic histories median Sharpe "
                           f"{median_sharpe:.2f}, {profitable_fraction*100:.0f}% profitable, "
                           f"5th-pctile Max-DD {p5_maxdd*100:.0f}%")
        reasons.append(f"{n_combo} combinatorial + {n_boot} block-bootstrap paths from "
                       f"{n_groups} purged real blocks (k={k})")

        sharpe_score = max(0.0, min(1.0, median_sharpe / max(2.0 * c.min_median_sharpe, 1e-9)))
        tail_score = max(0.0, 1.0 - abs(p5_maxdd) / max(abs(c.drawdown_ruin), 1e-9))
        score = round(0.4 * profitable_fraction + 0.4 * sharpe_score + 0.2 * tail_score, 4)

        metrics = {
            "n_groups": n_groups,
            "test_groups": k,
            "n_paths": len(paths),
            "n_combinatorial": n_combo,
            "n_bootstrap": n_boot,
            "median_sharpe": round(median_sharpe, 4),
            "mean_sharpe": round(float(sharpes.mean()), 4),
            "profitable_fraction": round(profitable_fraction, 4),
            "sharpe_positive_fraction": round(sharpe_positive_fraction, 4),
            "p5_max_drawdown": round(p5_maxdd, 4),
            "cvar5_max_drawdown": round(cvar_maxdd, 4),
            "median_max_drawdown": round(float(np.median(maxdds)), 4),
            "sharpe_dist": _round(percentile_summary(sharpes)),
            "max_drawdown_dist": _round(percentile_summary(maxdds)),
        }
        headline = (f"{len(paths)} paths | median Sharpe {median_sharpe:.2f} | "
                    f"{profitable_fraction*100:.0f}% profitable | p5 Max-DD {p5_maxdd*100:.0f}%")
        return EngineReport(
            ENGINE, KEY, verdict, score, headline,
            metrics=metrics,
            details={"blocks": block_meta,
                     "sharpe_distribution": _round(percentile_summary(sharpes)),
                     "max_drawdown_distribution": _round(percentile_summary(maxdds))},
            reasons=reasons,
        )

    # ── helpers ───────────────────────────────────────────────────────
    def _fit_groups(self, harness: WFOCVHarness) -> tuple[int, int]:
        """Cap ``n_groups`` so each real block keeps ≥ a warmup-plus margin of bars
        (otherwise blocks are all warmup and produce no trades); shrink ``k`` to
        stay below ``n_groups``.  Adapts CPCV to the available history."""
        c = self.cfg
        min_block = c.min_group_bars if c.min_group_bars > 0 else (self.cfg_warmup(harness) + 60)
        feasible = max(2, harness.min_bars() // max(1, min_block))
        n_groups = max(2, min(int(c.n_groups), int(feasible)))
        k = max(1, min(int(c.test_groups), n_groups - 1))
        if n_groups < c.n_groups:
            log.info("wfocv/cpcv: history allows only %d blocks (>=%d bars each), not %d",
                     n_groups, min_block, c.n_groups)
        return n_groups, k

    @staticmethod
    def cfg_warmup(harness: WFOCVHarness) -> int:
        return int(getattr(harness.base_cfg.backtest, "warmup_bars", 210))

    def _combinations(self, n: int, k: int) -> list:
        """All C(n, k) index combinations, or a seeded unique sample when that
        count exceeds ``max_paths``."""
        total = math.comb(n, k)
        if total <= self.cfg.max_paths:
            return [c for c in itertools.combinations(range(n), k)]
        seen: set = set()
        out: list = []
        guard = 0
        while len(out) < self.cfg.max_paths and guard < self.cfg.max_paths * 50:
            combo = tuple(sorted(self.rng.choice(n, size=k, replace=False).tolist()))
            if combo not in seen:
                seen.add(combo)
                out.append(combo)
            guard += 1
        return out

    def _path(self, idx, block_returns, block_r_mult, bpy: float, kind: str) -> dict:
        """Concatenate the chosen blocks' real return streams into one trajectory."""
        parts = [block_returns[i] for i in idx if len(block_returns[i])]
        if not parts:
            return {"kind": kind, "sharpe": 0.0, "total_return": 0.0,
                    "max_drawdown": 0.0, "avg_r": 0.0, "n_bars": 0}
        returns = np.concatenate(parts)
        m = path_metrics(returns, bpy)
        rmult = [block_r_mult[i] for i in idx if len(block_r_mult[i])]
        avg_r = float(np.concatenate(rmult).mean()) if rmult else 0.0
        m["kind"] = kind
        m["avg_r"] = round(avg_r, 4)
        m["sharpe"] = round(m["sharpe"], 4)
        m["total_return"] = round(m["total_return"], 4)
        m["max_drawdown"] = round(m["max_drawdown"], 4)
        return m


def _round(d: dict, nd: int = 4) -> dict:
    return {k: (round(v, nd) if isinstance(v, float) else v) for k, v in d.items()}
