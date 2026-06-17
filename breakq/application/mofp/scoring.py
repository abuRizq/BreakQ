"""The Composite Fitness Score (0-100).

Three categories, each blended from its own normalized sub-metrics, then folded
by category weight into one score.  Every raw metric is mapped onto [0, 1] by a
saturating ramp so no single dimension can dominate or run away:

    GROWTH               CAGR, profit factor
    CAPITAL PROTECTION   max-drawdown depth, drawdown duration
    OPERATIONAL HEALTH   win rate, avg R-multiple, trade frequency

The point of the blend is to refuse "Metric Tunnel Vision": a strategy can only
score highly by being *balanced*, not by maxing one pillar while another rots.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from breakq.shared.config import MOFPConfig
from .metrics import FitnessInputs


def _clamp01(x: float) -> float:
    return 0.0 if x < 0.0 else 1.0 if x > 1.0 else float(x)


def _ramp_up(x: float, lo: float, hi: float) -> float:
    """0 at/below ``lo``, 1 at/above ``hi`` (higher metric is better)."""
    if hi <= lo:
        return 1.0 if x >= hi else 0.0
    return _clamp01((x - lo) / (hi - lo))


def _ramp_down(x: float, good: float, bad: float) -> float:
    """1 at/below ``good``, 0 at/above ``bad`` (lower metric is better)."""
    if bad <= good:
        return 1.0 if x <= good else 0.0
    return _clamp01((bad - x) / (bad - good))


def _freq_score(freq: float, floor: float, target: float, hyper: float) -> float:
    """Trade-frequency score: punishes extreme inactivity, mildly penalizes
    pathological over-trading.  Ramps 0->1 between floor and target, holds the
    plateau, then decays toward 0.5 once frequency exceeds ``hyper``."""
    if freq <= 0:
        return 0.0
    if freq <= target:
        return _ramp_up(freq, floor, target)
    if freq <= hyper:
        return 1.0
    # soft over-trading decay (never below 0.5 — activity itself isn't fatal)
    return max(0.5, 1.0 - 0.5 * (freq - hyper) / max(hyper, 1.0))


@dataclass
class CategoryScore:
    """One scored category and the sub-scores that produced it."""
    name: str
    score: float                      # [0, 1]
    weight: float                     # category weight (pre-normalization)
    components: dict = field(default_factory=dict)  # {metric: {raw, score, weight}}

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "score": round(self.score, 4),
            "weight": round(self.weight, 4),
            "components": {
                k: {kk: (round(vv, 6) if isinstance(vv, float) else vv)
                    for kk, vv in v.items()}
                for k, v in self.components.items()
            },
        }


def _blend(components: dict) -> float:
    """Weighted mean of component sub-scores (weights need not sum to 1)."""
    tot_w = sum(c["weight"] for c in components.values())
    if tot_w <= 0:
        return 0.0
    return sum(c["score"] * c["weight"] for c in components.values()) / tot_w


def score_categories(inp: FitnessInputs, cfg: MOFPConfig) -> dict[str, CategoryScore]:
    """Compute the three category scores and their components."""
    n = cfg.normalization
    w = cfg.weights

    growth = {
        "cagr": {
            "raw": inp.cagr,
            "score": _ramp_up(inp.cagr, n.cagr_floor, n.cagr_target),
            "weight": n.w_cagr,
        },
        "profit_factor": {
            "raw": inp.profit_factor,
            "score": _ramp_up(inp.profit_factor, n.pf_floor, n.pf_target),
            "weight": n.w_pf,
        },
    }
    protection = {
        "max_drawdown": {
            "raw": inp.max_drawdown,
            "score": _ramp_down(abs(inp.max_drawdown), n.max_dd_good, n.max_dd_bad),
            "weight": n.w_max_dd,
        },
        "dd_duration": {
            "raw": inp.max_dd_duration_frac,
            "score": _ramp_down(inp.max_dd_duration_frac,
                                n.dd_duration_good_frac, n.dd_duration_bad_frac),
            "weight": n.w_dd_duration,
        },
    }
    operational = {
        "win_rate": {
            "raw": inp.win_rate,
            "score": _ramp_up(inp.win_rate, n.win_rate_floor, n.win_rate_target),
            "weight": n.w_win_rate,
        },
        "avg_r": {
            "raw": inp.avg_r,
            "score": _ramp_up(inp.avg_r, n.avg_r_floor, n.avg_r_target),
            "weight": n.w_avg_r,
        },
        "trade_frequency": {
            "raw": inp.trades_per_year,
            "score": _freq_score(inp.trades_per_year, n.trade_freq_floor,
                                 n.trade_freq_target, n.trade_freq_hyper),
            "weight": n.w_trade_freq,
        },
    }

    return {
        "growth": CategoryScore("growth", _blend(growth), w.growth, growth),
        "capital_protection": CategoryScore(
            "capital_protection", _blend(protection), w.capital_protection, protection),
        "operational_health": CategoryScore(
            "operational_health", _blend(operational), w.operational_health, operational),
    }


def composite_score(categories: dict[str, CategoryScore]) -> float:
    """Fold the categories into a single 0-100 score by (renormalized) weight."""
    tot_w = sum(c.weight for c in categories.values())
    if tot_w <= 0:
        return 0.0
    blended = sum(c.score * c.weight for c in categories.values()) / tot_w
    return round(100.0 * _clamp01(blended), 2)


# Letter grades for the human tier — a quick "is this tradeable" glance.
def grade(score: float) -> str:
    if score >= 80:
        return "A"
    if score >= 65:
        return "B"
    if score >= 50:
        return "C"
    if score >= 35:
        return "D"
    return "F"
