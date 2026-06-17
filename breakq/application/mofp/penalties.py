"""Trade-off Degradation Penalties — the Veto System.

When an *update* (parameter change, new leg, re-tune) is compared against a
*baseline*, the danger is an **unbalanced trade-off**: the headline metric
(CAGR / return) improves while a structural pillar quietly collapses.  This is
the fingerprint of Goodhart's Law — optimizing the target by sacrificing the
things the target was a proxy for.

For each pillar we measure how far it degraded beyond a tolerance.  A
degradation that coincides with a headline *improvement* is amplified (that is
exactly the tunnel-vision pattern worth punishing); a pillar that degrades while
the headline also degrades is just a worse strategy — penalized, but not
amplified.  Penalties aggregate into a single discount on the fitness score, and
crossing ``reject_threshold`` flips the verdict to ``REJECTED``.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from breakq.shared.config import MOFPConfig
from .metrics import FitnessInputs

_EPS = 1e-9


@dataclass
class PillarPenalty:
    """One pillar's degradation assessment."""
    name: str
    baseline: float
    new: float
    delta: float                  # signed change (new - baseline) in the pillar's natural units
    degradation: float            # [0, 1] severity beyond tolerance (0 = within tolerance)
    weight: float
    amplified: bool               # True if the Goodhart amplifier was applied
    penalty: float                # weighted, amplified contribution
    note: str

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "baseline": round(self.baseline, 6),
            "new": round(self.new, 6),
            "delta": round(self.delta, 6),
            "degradation": round(self.degradation, 4),
            "weight": round(self.weight, 4),
            "amplified": self.amplified,
            "penalty": round(self.penalty, 4),
            "note": self.note,
        }


@dataclass
class PenaltyReport:
    """Aggregate trade-off assessment of a new result vs. a baseline."""
    pillars: list                 # list[PillarPenalty]
    total_penalty: float          # [0, 1] discount applied to the fitness score
    rejected: bool                # aggregate penalty crossed reject_threshold
    headline_delta: float         # change in CAGR (the "target" being chased)
    reject_threshold: float

    def violations(self) -> list:
        return [p for p in self.pillars if p.degradation > 0]

    def to_dict(self) -> dict:
        return {
            "total_penalty": round(self.total_penalty, 4),
            "rejected": self.rejected,
            "reject_threshold": round(self.reject_threshold, 4),
            "headline_delta": round(self.headline_delta, 6),
            "pillars": [p.to_dict() for p in self.pillars],
        }


def _rel_worsening(base: float, new: float) -> float:
    """Relative deepening of a 'lower-is-better' magnitude (>=0 = worse)."""
    base_m, new_m = abs(base), abs(new)
    return (new_m - base_m) / max(base_m, _EPS)


def evaluate_penalties(base: FitnessInputs, new: FitnessInputs,
                       cfg: MOFPConfig) -> PenaltyReport:
    """Compare ``new`` against ``base`` and quantify unbalanced trade-offs."""
    p = cfg.penalty
    headline_up = new.cagr > base.cagr  # is the "target" being improved?
    headline_delta = new.cagr - base.cagr

    pillars: list[PillarPenalty] = []

    def add(name, base_v, new_v, raw_deg, weight, note, *, lower_is_better=False):
        # raw_deg is the fraction by which the pillar degraded beyond tolerance,
        # already clamped into [0, 1] by the caller.
        amplified = raw_deg > 0 and headline_up
        deg = raw_deg
        penalty = deg * weight * (p.goodhart_amplifier if amplified else 1.0)
        pillars.append(PillarPenalty(
            name=name, baseline=base_v, new=new_v, delta=(new_v - base_v),
            degradation=deg, weight=weight, amplified=amplified,
            penalty=penalty, note=note,
        ))

    # ── Capital protection ──────────────────────────────────────────
    dd_worse = _rel_worsening(base.max_drawdown, new.max_drawdown)
    add("max_drawdown", base.max_drawdown, new.max_drawdown,
        min(1.0, max(0.0, dd_worse - p.max_dd_worsen_tol)), p.w_max_dd,
        f"drawdown deepened {dd_worse*100:+.0f}% (tol {p.max_dd_worsen_tol*100:.0f}%)")

    dur_worse = _rel_worsening(base.max_dd_duration_frac, new.max_dd_duration_frac)
    add("dd_duration", base.max_dd_duration_frac, new.max_dd_duration_frac,
        min(1.0, max(0.0, dur_worse - p.dd_duration_worsen_tol)), p.w_dd_duration,
        f"drawdown duration grew {dur_worse*100:+.0f}% (tol {p.dd_duration_worsen_tol*100:.0f}%)")

    # ── Operational health ──────────────────────────────────────────
    wr_drop = base.win_rate - new.win_rate          # absolute (positive = worsened)
    add("win_rate", base.win_rate, new.win_rate,
        min(1.0, max(0.0, (wr_drop - p.win_rate_drop_tol) / max(p.win_rate_drop_tol, _EPS))),
        p.w_win_rate,
        f"win rate {(new.win_rate - base.win_rate)*100:+.1f}pts (tol {p.win_rate_drop_tol*100:.0f}pts)")

    r_drop = base.avg_r - new.avg_r                  # absolute R
    add("avg_r", base.avg_r, new.avg_r,
        min(1.0, max(0.0, (r_drop - p.avg_r_drop_tol) / max(p.avg_r_drop_tol, _EPS))),
        p.w_avg_r,
        f"avg R {(-r_drop):+.2f} (tol {p.avg_r_drop_tol:.2f})")

    pf_drop = (base.profit_factor - new.profit_factor) / max(base.profit_factor, _EPS)
    add("profit_factor", base.profit_factor, new.profit_factor,
        min(1.0, max(0.0, (pf_drop - p.profit_factor_drop_tol)
                     / max(1.0 - p.profit_factor_drop_tol, _EPS))),
        p.w_profit_factor,
        f"profit factor {(-pf_drop)*100:+.0f}% (tol {p.profit_factor_drop_tol*100:.0f}%)")

    # Trade-frequency collapse (relative drop in count).
    trade_drop = (base.trades - new.trades) / max(base.trades, _EPS)
    add("trades", float(base.trades), float(new.trades),
        min(1.0, max(0.0, (trade_drop - p.trade_collapse_tol)
                     / max(1.0 - p.trade_collapse_tol, _EPS))),
        p.w_trades,
        f"trade count {(-trade_drop)*100:+.0f}% (tol {p.trade_collapse_tol*100:.0f}%)")

    # ── Structural: concentration rising ────────────────────────────
    conc_rise = new.top_asset_share - base.top_asset_share   # absolute
    add("concentration", base.top_asset_share, new.top_asset_share,
        min(1.0, max(0.0, (conc_rise - p.concentration_rise_tol)
                     / max(1.0 - p.concentration_rise_tol, _EPS))),
        p.w_concentration,
        f"top-asset PnL share {conc_rise*100:+.0f}pts (tol {p.concentration_rise_tol*100:.0f}pts)")

    # Aggregate: normalize by total pillar weight so total_penalty is a [0, 1]
    # fraction (the worst case — every pillar maximally degraded & amplified —
    # would be goodhart_amplifier, so we cap at 1.0).
    tot_w = sum(pp.weight for pp in pillars) or 1.0
    total = sum(pp.penalty for pp in pillars) / tot_w
    total = min(1.0, max(0.0, total))

    return PenaltyReport(
        pillars=pillars,
        total_penalty=total,
        rejected=total >= p.reject_threshold,
        headline_delta=headline_delta,
        reject_threshold=p.reject_threshold,
    )
