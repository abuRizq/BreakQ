"""Bar-by-bar execution simulator with conservative fill assumptions.

Fill model, applied in this order on every bar (long shown; short mirrored):
  1. Stop check FIRST (conservative: if a bar touches both the stop and a
     target, the stop is assumed to fill). A gap open beyond the stop fills
     at the open, with adverse slippage.
  2. First target (TP1): partial scale-out at the limit price (or the open
     if the bar gapped beyond it - a favourable gap improves the fill).
     Optionally moves the stop to breakeven.
  3. Final target: takes the remainder off after TP1 has been hit.
  4. Trailing stop: a chandelier stop (extreme close in favour minus
     trail_atr_mult * current ATR) ratchets the stop, never loosening it.

Slippage / transaction costs.  By default (``execution.tca.enabled`` false) a
static ``slippage_bps`` is applied adversely on market/stop fills and limit-style
target fills assume the limit price.  When TCA is enabled the
:class:`~breakq.execution.tca.TCAModel` replaces the static model with an
Almgren-Chriss square-root market-impact estimate, hard participation ceilings
(capacity-aware partial fills on entry), and asymmetric maker/taker costs (limit
fills additionally require a strict *pierce* of the level, vaguely simulating
queue position).  Commissions are charged per side regardless.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import pandas as pd

from breakq.shared.config import ExecutionConfig, RiskConfig
from breakq.domain.models import Position, Signal, Trade
from breakq.domain.risk import position_size, round_to_step
from .portfolio import Portfolio
from .tca import TCAModel

log = logging.getLogger(__name__)

_MIN_REMAINDER = 1e-9


@dataclass(frozen=True)
class BarView:
    ts: object
    open: float
    high: float
    low: float
    close: float
    volume: float
    atr: float
    median_atr: float = float("nan")  # symbol's median ATR (TCA volatility proxy)


class ExecutionSimulator:
    def __init__(self, exec_cfg: ExecutionConfig, risk_cfg: RiskConfig):
        self.cfg = exec_cfg
        self.risk = risk_cfg
        self.slip = float(exec_cfg.slippage_bps) / 1e4
        self.fee_rate = float(exec_cfg.commission_bps) / 1e4
        self.tca_cfg = exec_cfg.tca
        self.tca = TCAModel(exec_cfg.tca)
        self.fut = exec_cfg.futures
        self.fut_on = self.fut is not None and self.fut.enabled
        if self.fut_on:
            # Resolve the immutable futures params once (out of the per-bar paths).
            lev = float(self.fut.leverage)
            self._leverage = lev if lev > 0 else 1.0
            self._liq_fee = float(self.fut.liquidation_fee_rate)
            self._funding_rate = float(self.fut.funding_rate)
            self._funding_interval_s = float(self.fut.funding_interval_hours) * 3600.0
            self._funding_td = pd.Timedelta(hours=float(self.fut.funding_interval_hours))
            # CFD swap: MT5 sign convention (negative annual pct = trader pays);
            # resolve to the positive daily fraction of notional PAID per day.
            self._swap_daily = -float(self.fut.swap_annual_pct) / 100.0 / 360.0

    def fee(self, notional: float) -> float:
        return abs(notional) * self.fee_rate

    # ── futures margin sizing ────────────────────────────────────────────────
    def _max_qty_for_margin(self, portfolio: Portfolio, equity: float, fill: float) -> float:
        """Largest qty whose initial margin (notional/leverage) fits the free
        collateral.  Applied **symmetrically** to longs and shorts — the fix for
        the legacy asymmetry where shorts minted unbounded free notional."""
        avail = portfolio.available_margin(equity)
        if avail <= 0 or fill <= 0:
            return 0.0
        return avail * self._leverage / fill

    def _apply_margin_cap(self, portfolio: Portfolio, equity: float,
                          fill: float, qty: float) -> float:
        """Cap *qty* by available margin (both directions) and round to qty_step."""
        qty = min(qty, self._max_qty_for_margin(portfolio, equity, fill))
        return round_to_step(qty, self.risk.qty_step)

    def _aum_scale(self, equity: float) -> float:
        """simulated_capital / equity, so a backtest's position *fraction* maps to
        the absolute notional an institutional book would actually trade.  1.0
        (no upscaling) when simulated_capital is unset or equity is non-positive."""
        cap = float(self.tca_cfg.simulated_capital)
        if cap > 0 and equity and equity > 0:
            return cap / equity
        return 1.0

    # ── entry ────────────────────────────────────────────────────────────────
    def open_from_signal(self, portfolio: Portfolio, sig: Signal,
                         ref_price: float, ts, equity: float,
                         bar: "BarView | None" = None,
                         scale: float = 1.0) -> Position | None:
        """Open a position from a signal at ref_price (next bar's open in a
        backtest) with adverse slippage. Returns None if it cannot be sized.

        When TCA is enabled (and the entry ``bar`` is available) the fill suffers
        the dynamic taker market-impact model and may be capacity-reduced.

        *scale* (default 1.0) is the floor-throttle's de-risking multiplier applied
        to position size (see ``risk.daily_brake.throttle_*``)."""
        s = sig.sign
        if not self.tca_cfg.enabled or bar is None:
            return self._open_static(portfolio, sig, ref_price, ts, equity, scale)

        # ── TCA entry: provisional size at the baseline taker spread ──
        base_bps = float(self.tca_cfg.taker_spread_bps)
        prov_fill = ref_price * (1.0 + s * base_bps / 1e4)
        if not math.isfinite(prov_fill) or prov_fill <= 0:
            return None
        if s * (prov_fill - sig.stop) <= 0:   # a gap put the open beyond the stop
            return None
        qty = position_size(equity, prov_fill, sig.stop, self.risk, scale)
        if qty <= 0:
            return None

        # ── capacity + square-root impact ──
        aum = self._aum_scale(equity)
        vol_ratio = self.tca.volatility_ratio(bar.atr, bar.median_atr)
        bar_notional = float(bar.volume) * float(ref_price)
        order_notional = qty * prov_fill * aum
        quote = self.tca.quote(
            order_notional=order_notional, bar_notional=bar_notional,
            vol_ratio=vol_ratio, maker=False, gap=False, cap_size=True,
        )
        if quote.reduced:
            qty *= quote.fill_fraction

        # ── final fill at the total adverse cost ──
        fill = ref_price * (1.0 + s * quote.slippage_bps / 1e4)
        if not math.isfinite(fill) or fill <= 0 or s * (fill - sig.stop) <= 0:
            return None
        if self.fut_on:
            # symmetric margin cap (both legs limited by free collateral)
            qty = self._apply_margin_cap(portfolio, equity, fill, qty)
        else:
            if s == 1:
                affordable = max(portfolio.cash, 0.0) / (fill * (1.0 + self.fee_rate))
                qty = min(qty, affordable)
            qty = round_to_step(qty, self.risk.qty_step)
        if qty <= 0:
            return None

        pos = portfolio.open_position(
            symbol=sig.symbol, direction=sig.direction, qty=qty,
            fill_price=fill, ts=ts, stop=sig.stop, targets=sig.targets,
            atr=sig.atr, strategy=sig.strategy, score=sig.score,
            fee=self.fee(qty * fill),
        )
        pos.entry_impact_bps = quote.impact_bps
        pos.entry_slippage_bps = quote.slippage_bps
        pos.entry_partial_reduction = quote.reduced
        pos.tca_aum_scale = aum
        return pos

    def _open_static(self, portfolio: Portfolio, sig: Signal,
                     ref_price: float, ts, equity: float,
                     scale: float = 1.0) -> Position | None:
        """Legacy static-slippage entry (TCA disabled) — unchanged behaviour."""
        s = sig.sign
        fill = ref_price * (1.0 + s * self.slip)
        if not math.isfinite(fill) or fill <= 0:
            return None
        # a gap can put the open beyond the stop; the setup is void
        if s * (fill - sig.stop) <= 0:
            return None
        qty = position_size(equity, fill, sig.stop, self.risk, scale)
        if self.fut_on:
            # symmetric margin cap (both legs limited by free collateral)
            qty = self._apply_margin_cap(portfolio, equity, fill, qty)
        elif s == 1:
            # legacy spot cash constraint for longs only
            affordable = max(portfolio.cash, 0.0) / (fill * (1.0 + self.fee_rate))
            qty = min(qty, affordable)
            qty = round_to_step(qty, self.risk.qty_step)
        if qty <= 0:
            return None
        pos = portfolio.open_position(
            symbol=sig.symbol, direction=sig.direction, qty=qty,
            fill_price=fill, ts=ts, stop=sig.stop, targets=sig.targets,
            atr=sig.atr, strategy=sig.strategy, score=sig.score,
            fee=self.fee(qty * fill),
        )
        pos.entry_slippage_bps = float(self.cfg.slippage_bps)
        return pos

    # ── exits ──────────────────────────────────────────────────────────────
    def exit_fill(self, pos: Position, ref: float, bar: "BarView | None",
                  qty: float, *, liquidity: str, gap: bool = False) -> tuple[float, float]:
        """Return ``(fill_price, impact_bps)`` for exiting ``qty`` of ``pos``.

        ``liquidity`` is ``"maker"`` (limit/take-profit: spread only) or
        ``"taker"`` (stop/market: spread + square-root impact).  ``gap`` applies
        the fixed gap multiplier.  With TCA disabled this reproduces the legacy
        static model exactly (maker fills at the limit, taker at ref*(1-/+slip))."""
        s = pos.sign
        if not self.tca_cfg.enabled:
            if liquidity == "maker":
                return ref, 0.0
            return ref * (1.0 - s * self.slip), 0.0
        if liquidity == "maker":
            bps = float(self.tca_cfg.maker_spread_bps)
            return ref * (1.0 - s * bps / 1e4), 0.0
        vol_ratio = self.tca.volatility_ratio(bar.atr, bar.median_atr) if bar else 1.0
        bar_notional = (float(bar.volume) * float(ref)) if bar else 0.0
        order_notional = abs(qty) * float(ref) * float(getattr(pos, "tca_aum_scale", 1.0))
        q = self.tca.quote(
            order_notional=order_notional, bar_notional=bar_notional,
            vol_ratio=vol_ratio, maker=False, gap=gap, cap_size=False,
        )
        return ref * (1.0 - s * q.slippage_bps / 1e4), q.impact_bps

    def close_full(self, portfolio: Portfolio, pos: Position, ref: float,
                   bar: "BarView | None", ts, reason: str) -> Trade | None:
        """Force-close the *entire* position at ``ref`` as a taker exit (spread +
        impact) and book it with the standard taker fee — the shared kernel
        behind the loss-guard flatten and the end-of-data liquidation.  Returns
        the resulting Trade (or None if nothing was closed)."""
        px, imp = self.exit_fill(pos, ref, bar, pos.qty, liquidity="taker")
        return portfolio.close_partial(
            pos, pos.qty, px, self.fee(pos.qty * px), ts, reason, imp)

    # ── futures: funding + liquidation ──────────────────────────────────────
    def accrue_funding(self, portfolio: Portfolio, pos: Position, bar: "BarView") -> float:
        """Settle perpetual funding for every whole funding interval elapsed
        since the position's last settlement up to ``bar.ts``.

        Funding cashflow per interval = ``sign * rate * mark_notional`` (a
        positive rate => longs pay shorts).  The amount the trader *pays* is
        debited from the wallet and accumulated on the position so it folds into
        the trade's net PnL at close (preserving ``final = initial + Σ pnl``).
        Returns the funding charged on this bar (0 when disabled / no interval).
        """
        if not self.fut_on or self._funding_rate == 0.0 or self._funding_interval_s <= 0:
            return 0.0
        last = pos.last_funding_ts or pos.entry_ts
        try:
            elapsed_s = (bar.ts - last).total_seconds()
        except (TypeError, AttributeError):
            return 0.0
        n = int(elapsed_s // self._funding_interval_s)
        if n <= 0:
            return 0.0
        pos.last_funding_ts = last + self._funding_td * n
        amt = pos.sign * self._funding_rate * pos.notional(bar.close) * n  # >0 = trader pays
        portfolio.cash -= amt
        pos.funding_paid += amt
        return amt

    def accrue_swap(self, portfolio: Portfolio, pos: Position, bar: "BarView") -> float:
        """Settle the CFD overnight swap for every whole 24h the position has
        been held since the last settlement up to ``bar.ts``.

        Unlike perpetual funding the charge is SYMMETRIC — longs and shorts
        both pay ``|swap_annual_pct|/360`` of the mark notional per day held
        (MT5 quotes a negative annual pct on both sides for a cost, e.g. FTMO
        crypto CFDs at about -30).  Folded into ``funding_paid`` so it rides
        the existing net-PnL fold and the trades/ledger "funding" column,
        preserving ``final = initial + Σ pnl``.  Uses only elapsed bar time —
        no future bars — so the no-lookahead invariant holds.
        """
        if not self.fut_on or self._swap_daily == 0.0:
            return 0.0
        last = pos.last_swap_ts or pos.entry_ts
        try:
            elapsed_s = (bar.ts - last).total_seconds()
        except (TypeError, AttributeError):
            return 0.0
        n = int(elapsed_s // 86400.0)
        if n <= 0:
            return 0.0
        pos.last_swap_ts = last + pd.Timedelta(days=n)
        amt = self._swap_daily * pos.notional(bar.close) * n  # >0 = trader pays, either side
        portfolio.cash -= amt
        pos.funding_paid += amt
        return amt

    def _check_liquidation(self, portfolio: Portfolio, pos: Position,
                           bar: "BarView") -> Trade | None:
        """Force-close the whole position at its maintenance-margin liquidation
        level when the bar reaches it *before* the protective stop.  Returns the
        liquidation Trade, or None if not liquidated."""
        if not self.fut_on or not pos.liq_price or pos.liq_price <= 0:
            return None
        s = pos.sign
        liq = pos.liq_price
        # Liquidation only matters when the liq level is closer to entry than the
        # stop (otherwise the resting stop fills first on the way there).
        liq_closer = (liq > pos.stop) if s == 1 else (liq < pos.stop)
        if not liq_closer:
            return None
        o, h, l = bar.open, bar.high, bar.low
        gap = s * (o - liq) <= 0          # opened already through the liq level
        reached = gap or ((l <= liq) if s == 1 else (h >= liq))
        if not reached:
            return None
        ref = o if gap else liq
        px, imp = self.exit_fill(pos, ref, bar, pos.qty, liquidity="taker", gap=gap)
        # commission + a liquidation penalty on the notional (the exchange's
        # liquidation clearance fee); together this bounds the loss at ~margin.
        notl = pos.notional(px)
        fee = self.fee(notl) + self._liq_fee * notl
        return portfolio.close_partial(pos, pos.qty, px, fee, bar.ts, "liquidation", imp)

    def _target_hit(self, s: int, h: float, l: float, level: float) -> bool:
        """Limit-fill trigger.  With TCA on, a maker order requires the price to
        strictly *pierce* the level (queue-position proxy); otherwise a touch
        fills (legacy)."""
        if self.tca_cfg.enabled:
            return h > level if s == 1 else l < level
        return h >= level if s == 1 else l <= level

    def manage_bar(self, portfolio: Portfolio, pos: Position, bar: BarView) -> list[Trade]:
        """Apply the fill model to one closed bar. Returns completed trades."""
        done: list[Trade] = []
        s = pos.sign
        o, h, l, c = bar.open, bar.high, bar.low, bar.close
        pos.last_managed_ts = bar.ts

        # 0) futures: settle perpetual funding for elapsed intervals, then check
        #    for a maintenance-margin liquidation (caps the loss at ~the margin).
        if self.fut_on:
            self.accrue_funding(portfolio, pos, bar)
            self.accrue_swap(portfolio, pos, bar)
            liq = self._check_liquidation(portfolio, pos, bar)
            if liq is not None:
                done.append(liq)
                return done

        # 1) stop first (conservative)
        if s * (o - pos.stop) <= 0:
            px, imp = self.exit_fill(pos, o, bar, pos.qty, liquidity="taker", gap=True)
            t = portfolio.close_partial(pos, pos.qty, px, self.fee(pos.qty * px), bar.ts, "stop_gap", imp)
            if t:
                done.append(t)
            return done
        if (s == 1 and l <= pos.stop) or (s == -1 and h >= pos.stop):
            px, imp = self.exit_fill(pos, pos.stop, bar, pos.qty, liquidity="taker")
            t = portfolio.close_partial(pos, pos.qty, px, self.fee(pos.qty * px), bar.ts, "stop", imp)
            if t:
                done.append(t)
            return done

        # 2) first target: partial scale-out (maker)
        if not pos.tp1_done and pos.targets:
            t1 = pos.targets[0]
            if self._target_hit(s, h, l, t1):
                ref = o if s * (o - t1) >= 0 else t1  # favourable gap improves the fill
                px, imp = self.exit_fill(pos, ref, bar, pos.qty * float(self.cfg.tp1_fraction), liquidity="maker")
                qty = pos.qty * float(self.cfg.tp1_fraction)
                if pos.qty - qty < _MIN_REMAINDER:
                    qty = pos.qty
                t = portfolio.close_partial(pos, qty, px, self.fee(qty * px), bar.ts, "tp1", imp)
                pos.tp1_done = True
                if t:
                    done.append(t)
                    return done
                if self.cfg.breakeven_after_tp1:
                    pos.stop = max(pos.stop, pos.entry_price) if s == 1 else min(pos.stop, pos.entry_price)

        # 3) final target on the remainder (maker)
        if (
            pos.qty > _MIN_REMAINDER
            and self.cfg.exit_at_final_target
            and pos.tp1_done
            and len(pos.targets) >= 2
        ):
            tf = pos.targets[-1]
            if self._target_hit(s, h, l, tf):
                ref = o if s * (o - tf) >= 0 else tf
                px, imp = self.exit_fill(pos, ref, bar, pos.qty, liquidity="maker")
                t = portfolio.close_partial(pos, pos.qty, px, self.fee(pos.qty * px), bar.ts, "target", imp)
                if t:
                    done.append(t)
                    return done

        # 4) chandelier trail on the close
        if pos.qty > _MIN_REMAINDER:
            pos.high_water = max(pos.high_water, c) if s == 1 else min(pos.high_water, c)
            if (pos.tp1_done or self.cfg.trail_from_entry) and math.isfinite(bar.atr) and bar.atr > 0:
                trail = pos.high_water - s * float(self.cfg.trail_atr_mult) * bar.atr
                pos.stop = max(pos.stop, trail) if s == 1 else min(pos.stop, trail)
        return done
