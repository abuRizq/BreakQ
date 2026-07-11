"""Suite 8 — fitness: is the strategy holistically healthy?

The MOFP successor (anti-Goodhart): a balanced 0-100 score over growth /
capital-protection / operational-health ramps, absolute kill-switches that
floor the FINAL verdict to VETOED, and (when a comparison baseline config is
supplied) trade-off degradation penalties that veto a headline improvement
bought by wrecking another pillar.  Pure evaluator — zero extra backtests.
"""
from __future__ import annotations

import math
import time

import numpy as np
import pandas as pd

from ..kernel.tasks import EvalRecord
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


# ── inputs ───────────────────────────────────────────────────────────────────

def longest_drawdown_fraction(equity: pd.Series) -> float:
    """Longest run of bars failing to make a new equity high, as a fraction."""
    if equity is None or len(equity) < 2:
        return 0.0
    peak = equity.cummax()
    under = (equity < peak).to_numpy()
    longest = run = 0
    for u in under:
        run = run + 1 if u else 0
        longest = max(longest, run)
    return longest / len(equity)


def profit_concentration(trades) -> tuple[float, float, str | None, int]:
    """(HHI, top_share, top_symbol, n_assets) of positive PnL by symbol."""
    by_sym: dict[str, float] = {}
    symbols = set()
    for t in trades or ():
        symbols.add(t.symbol)
        if t.pnl > 0:
            by_sym[t.symbol] = by_sym.get(t.symbol, 0.0) + t.pnl
    total = sum(by_sym.values())
    n_assets = max(len(symbols), len(by_sym))
    if total <= 0:
        return 1.0, 1.0, None, n_assets
    shares = {s: p / total for s, p in by_sym.items()}
    top_symbol = max(shares, key=shares.get)
    return (float(sum(v * v for v in shares.values())),
            float(shares[top_symbol]), top_symbol, n_assets)


def fitness_inputs(rec: EvalRecord, bars_per_year: float) -> dict:
    """Distill an EvalRecord (FULL capture) into the pillar metrics."""
    pf = rec.metric("profit_factor", 0.0)
    if not math.isfinite(pf):
        pf = 999.0                       # infinite PF (no losers) clamps
    n_bars = rec.returns.size if rec.returns is not None else 0
    years = n_bars / bars_per_year if bars_per_year > 0 and n_bars else 0.0
    hhi, top_share, top_symbol, n_assets = profit_concentration(rec.trades)
    return {
        "cagr": rec.metric("cagr", 0.0),
        "profit_factor": pf,
        "max_drawdown": abs(rec.metric("max_drawdown", 0.0)),
        "dd_duration_frac": longest_drawdown_fraction(rec.equity),
        "win_rate": rec.metric("win_rate", 0.0),
        "avg_r": rec.metric("avg_r", 0.0),
        "trades_per_year": (rec.n_trades / years) if years > 0 else 0.0,
        "n_trades": rec.n_trades,
        "concentration_hhi": hhi,
        "top_asset_share": top_share,
        "top_asset": top_symbol,
        "n_assets": n_assets,
        "total_return": rec.metric("total_return", 0.0),
    }


# ── ramps & scoring ──────────────────────────────────────────────────────────

def _ramp_up(x: float, lo: float, hi: float) -> float:
    if hi <= lo:
        return 1.0 if x >= hi else 0.0
    return clip01((x - lo) / (hi - lo))


def _ramp_down(x: float, good: float, bad: float) -> float:
    if bad <= good:
        return 1.0 if x <= good else 0.0
    return clip01(1.0 - (x - good) / (bad - good))


def _freq_score(freq: float, norm) -> float:
    if freq <= 0:
        return 0.0
    if freq < norm.trade_freq_target:
        return _ramp_up(freq, norm.trade_freq_floor, norm.trade_freq_target)
    if freq <= norm.trade_freq_hyper:
        return 1.0
    # Over-trading decays softly, never below 0.5 (frequency alone is not ruin).
    return max(0.5, 1.0 - 0.5 * (freq - norm.trade_freq_hyper) / norm.trade_freq_hyper)


def score_categories(inputs: dict, norm, weights) -> dict:
    growth = (
        norm.w_cagr * _ramp_up(inputs["cagr"], norm.cagr_floor, norm.cagr_target)
        + norm.w_pf * _ramp_up(inputs["profit_factor"], norm.pf_floor, norm.pf_target)
    ) / max(norm.w_cagr + norm.w_pf, 1e-9)
    protection = (
        norm.w_max_dd * _ramp_down(inputs["max_drawdown"], norm.max_dd_good, norm.max_dd_bad)
        + norm.w_dd_duration * _ramp_down(inputs["dd_duration_frac"],
                                          norm.dd_duration_good_frac,
                                          norm.dd_duration_bad_frac)
    ) / max(norm.w_max_dd + norm.w_dd_duration, 1e-9)
    health = (
        norm.w_win_rate * _ramp_up(inputs["win_rate"], norm.win_rate_floor, norm.win_rate_target)
        + norm.w_avg_r * _ramp_up(inputs["avg_r"], norm.avg_r_floor, norm.avg_r_target)
        + norm.w_trade_freq * _freq_score(inputs["trades_per_year"], norm)
    ) / max(norm.w_win_rate + norm.w_avg_r + norm.w_trade_freq, 1e-9)
    return {"growth": growth, "capital_protection": protection,
            "operational_health": health}


def composite_score(categories: dict, weights) -> float:
    w = {"growth": weights.growth, "capital_protection": weights.capital_protection,
         "operational_health": weights.operational_health}
    total_w = sum(w.values())
    if total_w <= 0:
        return 0.0
    return clip01(sum(categories[k] * w[k] for k in w) / total_w) * 100.0


# ── kill-switches & penalties ────────────────────────────────────────────────

def evaluate_kill_switches(inputs: dict, ks) -> list[tuple[str, str]]:
    """[(name, reason)] of tripped absolute floors."""
    tripped = []
    if inputs["max_drawdown"] > ks.max_drawdown_limit:
        tripped.append(("max_drawdown",
                        f"max drawdown {inputs['max_drawdown']:.1%} exceeds the "
                        f"{ks.max_drawdown_limit:.0%} ruin limit"))
    if inputs["win_rate"] < ks.win_rate_floor:
        tripped.append(("win_rate",
                        f"win rate {inputs['win_rate']:.1%} below the "
                        f"{ks.win_rate_floor:.0%} floor"))
    if (inputs["n_assets"] >= ks.min_assets_for_concentration
            and inputs["top_asset_share"] > ks.concentration_limit):
        tripped.append(("profit_concentration",
                        f"{inputs['top_asset_share']:.0%} of positive PnL from "
                        f"one asset ({inputs['top_asset']}) — toxic concentration"))
    if inputs["profit_factor"] <= ks.min_profit_factor:
        tripped.append(("profit_factor",
                        f"profit factor {inputs['profit_factor']:.2f} at/below "
                        f"{ks.min_profit_factor:.2f} — net-unprofitable mechanics"))
    return tripped


def _rel_worsening(base: float, new: float) -> float:
    return (abs(new) - abs(base)) / max(abs(base), 1e-9)


def evaluate_penalties(base: dict, new: dict, pcfg) -> dict:
    """Trade-off degradation vs a comparison baseline (the Goodhart veto)."""
    headline_up = new["cagr"] > base["cagr"]
    items: list[dict] = []
    total_w = 0.0

    def add(pillar: str, raw_deg: float, weight: float):
        nonlocal total_w
        total_w += weight
        deg = clip01(raw_deg)
        amplified = deg > 0 and headline_up
        penalty = deg * weight * (pcfg.goodhart_amplifier if amplified else 1.0)
        if deg > 0:
            items.append({"pillar": pillar, "degradation": round(deg, 4),
                          "amplified": amplified, "penalty": round(penalty, 4)})
        return penalty

    total = 0.0
    total += add("max_drawdown",
                 _rel_worsening(base["max_drawdown"], new["max_drawdown"])
                 - pcfg.max_dd_worsen_tol, pcfg.w_max_dd)
    total += add("dd_duration",
                 _rel_worsening(base["dd_duration_frac"], new["dd_duration_frac"])
                 - pcfg.dd_duration_worsen_tol, pcfg.w_dd_duration)
    total += add("win_rate",
                 ((base["win_rate"] - new["win_rate"]) - pcfg.win_rate_drop_tol)
                 / max(pcfg.win_rate_drop_tol, 1e-9), pcfg.w_win_rate)
    total += add("avg_r",
                 ((base["avg_r"] - new["avg_r"]) - pcfg.avg_r_drop_tol)
                 / max(pcfg.avg_r_drop_tol, 1e-9), pcfg.w_avg_r)
    pf_drop = (base["profit_factor"] - new["profit_factor"]) / max(base["profit_factor"], 1e-9)
    total += add("profit_factor",
                 (pf_drop - pcfg.profit_factor_drop_tol) / (1 - pcfg.profit_factor_drop_tol),
                 pcfg.w_profit_factor)
    trade_drop = (base["n_trades"] - new["n_trades"]) / max(base["n_trades"], 1)
    total += add("trades",
                 (trade_drop - pcfg.trade_collapse_tol) / (1 - pcfg.trade_collapse_tol),
                 pcfg.w_trades)
    conc_rise = new["top_asset_share"] - base["top_asset_share"]
    total += add("concentration",
                 (conc_rise - pcfg.concentration_rise_tol) / (1 - pcfg.concentration_rise_tol),
                 pcfg.w_concentration)

    total = clip01(total / max(total_w, 1e-9))
    return {"total": total, "rejected": total >= pcfg.reject_threshold,
            "items": items, "headline_up": headline_up}


# ── the suite ────────────────────────────────────────────────────────────────

class FitnessSuite(Suite):
    name = "fitness"
    critical = False

    def evaluate(self, records) -> SuiteReport:
        t0 = time.perf_counter()
        ctx = self.ctx
        fcfg = ctx.vcfg.fitness
        base = ctx.baseline
        if not base.ok:
            return skip_report(self.name, f"baseline failed: {base.error}",
                               inconclusive=True)

        inputs = fitness_inputs(base, ctx.bars_per_year)
        categories = score_categories(inputs, fcfg.normalization, fcfg.weights)
        raw_score = composite_score(categories, fcfg.weights)
        tripped = evaluate_kill_switches(inputs, fcfg.kill_switch)

        gates: list[Gate] = []
        for name, reason in tripped:
            gates.append(Gate(key=f"kill_{name}", verdict=FAIL, value=None,
                              threshold=None, op="abs", message=reason,
                              suggestion=Suggestion(
                                  "risk.risk_per_trade", "lower",
                                  f"{self.name}/kill_{name}",
                                  "An absolute operational floor tripped — "
                                  "de-risk or restructure before re-validating.")))

        penalty_info = None
        score = raw_score
        comparison = ctx.extras.get("fitness_baseline")
        if comparison is not None:
            penalty_info = evaluate_penalties(comparison, inputs, fcfg.penalty)
            score = round(raw_score * (1.0 - penalty_info["total"]), 2)
            if penalty_info["rejected"]:
                worst = max(penalty_info["items"], key=lambda i: i["penalty"],
                            default=None)
                gates.append(Gate(
                    key="goodhart_veto", verdict=FAIL,
                    value=penalty_info["total"],
                    threshold=fcfg.penalty.reject_threshold, op="<",
                    message="trade-off veto: pillars degraded beyond tolerance "
                            "vs the comparison baseline"
                            + (f" (worst: {worst['pillar']})" if worst else ""),
                    suggestion=Suggestion(
                        "strategies", "investigate", f"{self.name}/goodhart_veto",
                        "The headline gain was bought by degrading "
                        f"{worst['pillar'] if worst else 'another pillar'} — "
                        "relax the change or protect that pillar explicitly."),
                ))

        if tripped:
            score = 0.0
        if not gates:
            # Health bands as a soft gate: weak balance is a WARN, not a FAIL.
            weakest = min(categories, key=categories.get)
            if score < 50.0:
                gates.append(Gate(
                    key="balanced_health", verdict=WARN, value=score,
                    threshold=50.0, op=">=",
                    message=f"composite fitness {score:.1f} < 50 "
                            f"(weakest pillar: {weakest})"))
            else:
                gates.append(Gate(key="balanced_health", verdict=PASS,
                                  value=score, threshold=50.0, op=">=",
                                  message=f"composite fitness {score:.1f}"))

        metrics = {
            "score": round(score, 2), "raw_score": round(raw_score, 2),
            "category_scores": {k: round(v * 100.0, 1) for k, v in categories.items()},
            "penalty": round(penalty_info["total"], 4) if penalty_info else 0.0,
            "cagr": round(inputs["cagr"], 4),
            "profit_factor": round(inputs["profit_factor"], 3),
            "max_drawdown": round(inputs["max_drawdown"], 4),
            "dd_duration_frac": round(inputs["dd_duration_frac"], 3),
            "win_rate": round(inputs["win_rate"], 4),
            "avg_r": round(inputs["avg_r"], 4),
            "trades_per_year": round(inputs["trades_per_year"], 1),
            "concentration_hhi": round(inputs["concentration_hhi"], 4),
            "top_asset_share": round(inputs["top_asset_share"], 4),
        }
        reasons = [g.message for g in gates if g.verdict in (WARN, FAIL)]
        return SuiteReport(
            suite=self.name, verdict=fold_gates(gates), score=score,
            gates=gates, metrics=metrics,
            details={"inputs": inputs,
                     "penalties": penalty_info["items"] if penalty_info else []},
            reasons=reasons,
            kill_switches=[name for name, _ in tripped],
            elapsed_s=time.perf_counter() - t0,
        )
