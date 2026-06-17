"""Hard Kill-Switches — absolute operational floors.

These are *non-negotiable* viability gates.  A strategy can post a stellar
Sharpe and a triple-digit return and still be untradeable in practice — because
its worst drawdown would have triggered a margin call, its win rate is below
what a human can psychologically sustain, or its entire edge rides on one lucky
asset.  If ANY kill-switch trips, the fitness score is forced to 0 and the
status to ``NON_VIABLE``, no matter how good the headline numbers look.
"""
from __future__ import annotations

from dataclasses import dataclass

from breakq.shared.config import MOFPConfig
from .metrics import FitnessInputs


@dataclass
class KillSwitch:
    """The outcome of one absolute-floor check."""
    name: str
    triggered: bool
    value: float
    limit: float
    reason: str

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "triggered": self.triggered,
            "value": round(self.value, 4),
            "limit": round(self.limit, 4),
            "reason": self.reason,
        }


def evaluate_kill_switches(inp: FitnessInputs, cfg: MOFPConfig) -> list[KillSwitch]:
    """Run every hard floor and return one :class:`KillSwitch` per check."""
    ks = cfg.kill_switch
    out: list[KillSwitch] = []

    # 1) Max-drawdown ruin gate.
    dd = abs(inp.max_drawdown)
    out.append(KillSwitch(
        name="max_drawdown",
        triggered=dd > ks.max_drawdown_limit,
        value=dd,
        limit=ks.max_drawdown_limit,
        reason=(f"max drawdown {dd*100:.1f}% exceeds the {ks.max_drawdown_limit*100:.0f}% "
                f"institutional ruin threshold"
                if dd > ks.max_drawdown_limit
                else f"max drawdown {dd*100:.1f}% within {ks.max_drawdown_limit*100:.0f}% limit"),
    ))

    # 2) Win-rate psychological floor.
    out.append(KillSwitch(
        name="win_rate",
        triggered=inp.win_rate < ks.win_rate_floor,
        value=inp.win_rate,
        limit=ks.win_rate_floor,
        reason=(f"win rate {inp.win_rate*100:.1f}% below the {ks.win_rate_floor*100:.0f}% "
                f"sustainable floor (untradeable in practice)"
                if inp.win_rate < ks.win_rate_floor
                else f"win rate {inp.win_rate*100:.1f}% above {ks.win_rate_floor*100:.0f}% floor"),
    ))

    # 3) Profit-concentration toxicity (only meaningful with a real universe).
    conc_applies = inp.n_assets >= ks.min_assets_for_concentration
    conc_trip = conc_applies and inp.top_asset_share > ks.concentration_limit
    out.append(KillSwitch(
        name="profit_concentration",
        triggered=conc_trip,
        value=inp.top_asset_share,
        limit=ks.concentration_limit,
        reason=(f"toxic concentration: {inp.top_asset or '?'} owns "
                f"{inp.top_asset_share*100:.0f}% of positive PnL (> {ks.concentration_limit*100:.0f}%)"
                if conc_trip
                else (f"top asset {inp.top_asset_share*100:.0f}% of PnL within "
                      f"{ks.concentration_limit*100:.0f}% limit"
                      if conc_applies
                      else f"only {inp.n_assets} asset(s); concentration gate not applied")),
    ))

    # 4) Net-profitability floor — a money-loser can't be "healthy".
    pf = inp.profit_factor
    out.append(KillSwitch(
        name="profit_factor",
        triggered=pf <= ks.min_profit_factor,
        value=pf,
        limit=ks.min_profit_factor,
        reason=(f"profit factor {pf:.2f} <= {ks.min_profit_factor:.2f} (does not make money)"
                if pf <= ks.min_profit_factor
                else f"profit factor {pf:.2f} above {ks.min_profit_factor:.2f}"),
    ))

    return out


def any_triggered(switches: list[KillSwitch]) -> bool:
    return any(s.triggered for s in switches)
