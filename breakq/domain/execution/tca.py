"""Enterprise-grade Transaction Cost Analysis (TCA).

A *pure cost calculator* implementing the institutional execution model used by
quant funds (AQR / Two Sigma style): the **Almgren-Chriss square-root law of
market impact**, **hard participation ceilings**, and **asymmetric maker/taker**
costs.  It owns no state and references only the bar it is quoting, so it
preserves the backtester's strict causality invariant.

The model is engaged only when ``execution.tca.enabled`` is true; otherwise the
:class:`~breakq.execution.simulator.ExecutionSimulator` keeps its legacy static
``slippage_bps`` behaviour bit-for-bit.

Three pillars (mirrors ``ExecutionConfig.tca`` in config.py):

1. **Square-Root Law of Market Impact** — impact scales *concavely*, never
   linearly or exponentially::

       impact_bps = gamma_constant * vol_ratio * sqrt(participation)

   where ``participation = order_notional / bar_notional`` and
   ``vol_ratio = clip(current_ATR / median_ATR, 0, vol_ratio_cap)`` (the cap
   stops a single news-spike bar producing an absurd infinite penalty).

2. **Participation-Rate Ceiling** — an order whose participation exceeds
   ``max_participation_rate`` is **not** charged runaway slippage.  For an entry
   it is *REDUCEd*: only the capacity-limited size fills (a partial fill), the
   remainder is discarded, and impact is evaluated at the capped participation.
   For an exit the cap simply bounds the impact (you can always get out).

3. **Asymmetric Execution & Capped Gaps** —
     * maker (limit / take-profit): minimal baseline spread, *no* impact;
     * taker (stop / market): baseline spread + full square-root impact;
     * gap (stop blown through): baseline spread + impact * ``gap_multiplier``
       (a fixed multiplier — deliberately avoids unbounded exponential math).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from breakq.shared.config import TCAConfig


@dataclass(frozen=True)
class ImpactQuote:
    """The outcome of pricing one order through the TCA model.

    ``slippage_bps`` is the total adverse cost (baseline spread + market impact)
    to apply to the fill; ``impact_bps`` isolates the square-root market-impact
    component (the novel TCA quantity logged to the ledger).
    """

    slippage_bps: float       # total adverse cost in bps (spread + impact[*gap])
    impact_bps: float         # square-root market-impact component only
    participation: float      # requested order_notional / bar_notional (pre-cap)
    fill_fraction: float      # 1.0 unless a capacity cap forced a partial fill
    reduced: bool             # True iff the participation cap shrank the order


class TCAModel:
    """Stateless transaction-cost calculator (see module docstring)."""

    def __init__(self, cfg: TCAConfig):
        self.cfg = cfg

    # ── volatility proxy ────────────────────────────────────────────────────
    def volatility_ratio(self, atr: float, median_atr: float) -> float:
        """``current_ATR / median_ATR`` clipped to ``[0, vol_ratio_cap]``.

        Falls back to a neutral 1.0 when the median is unavailable so the model
        degrades gracefully on data without an ATR history.
        """
        if (median_atr is None or not math.isfinite(median_atr) or median_atr <= 0
                or atr is None or not math.isfinite(atr) or atr <= 0):
            return 1.0
        ratio = atr / median_atr
        if not math.isfinite(ratio) or ratio < 0:
            return 1.0
        return min(ratio, float(self.cfg.vol_ratio_cap))

    # ── core pricing ────────────────────────────────────────────────────────
    def quote(self, *, order_notional: float, bar_notional: float,
              vol_ratio: float, maker: bool, gap: bool = False,
              cap_size: bool = False) -> ImpactQuote:
        """Price one order.

        Parameters
        ----------
        order_notional : the (AUM-scaled) absolute notional of the order.
        bar_notional   : the traded notional available on the bar (volume*price).
        vol_ratio      : output of :meth:`volatility_ratio`.
        maker          : True for limit/take-profit (spread only, no impact).
        gap            : True for a stop blown through by a gap (impact*gap_mult).
        cap_size       : True for entries — exceeding the participation ceiling
                         shrinks the order (partial fill) and sets ``reduced``.
        """
        cfg = self.cfg
        cap = float(cfg.max_participation_rate)

        # Participation: undefined if there is no traded notional on the bar.
        if bar_notional is None or not math.isfinite(bar_notional) or bar_notional <= 0 \
                or order_notional is None or not math.isfinite(order_notional) or order_notional <= 0:
            participation = 0.0
        else:
            participation = order_notional / bar_notional

        # Participation ceiling.
        fill_fraction = 1.0
        reduced = False
        part_for_impact = participation
        if cap > 0 and participation > cap:
            part_for_impact = cap
            if cap_size:
                fill_fraction = cap / participation
                reduced = True

        # Square-root market impact (taker only; makers provide liquidity).
        if maker:
            impact_bps = 0.0
            spread_bps = float(cfg.maker_spread_bps)
        else:
            impact_bps = float(cfg.gamma_constant) * float(vol_ratio) * math.sqrt(max(part_for_impact, 0.0))
            if gap:
                impact_bps *= float(cfg.gap_multiplier)
            spread_bps = float(cfg.taker_spread_bps)

        return ImpactQuote(
            slippage_bps=spread_bps + impact_bps,
            impact_bps=impact_bps,
            participation=participation,
            fill_fraction=fill_fraction,
            reduced=reduced,
        )
