"""Shared FTMO-style mechanical loss guard (daily brake + static floor +
responsive throttle).

This is the single, pure home for the prop-firm loss-line decision logic.  It
owns *only* the decision state (UTC-day rollover, the static-floor / daily-halt
triggers, and the responsive de-risking ramp); the position-flattening mechanics
stay in each caller, because the backtester and the live paper trader close the
book through different plumbing.  Both drive the *same* ``LossGuard`` so a live
funded account gets exactly the protection the backtest is validated against
(previously the brake/throttle existed only inside the backtester).

No IO and no position imports => domain-pure.  Every decision reads only the
equity it is handed for the current bar/cycle (no future bars), so the
no-lookahead invariant is preserved exactly as in the inline implementation.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from breakq.shared.config import DailyBrakeConfig, EquityScalingConfig


@dataclass(frozen=True)
class GuardDecision:
    """What the caller must do on the bar/cycle just evaluated.

    ``reason`` ("static_floor_stop" | "daily_brake_halt" | "") names *which*
    line tripped; the guard's own ``stopped`` / ``halted_today`` instance state
    carries the persistent flags (so the decision stays a minimal what-to-do-now
    signal — no redundant copies of that state to keep in sync)."""
    flatten: bool = False     # force-close the whole book now (taker exit)
    reason: str = ""          # "static_floor_stop" | "daily_brake_halt" | ""


# Shared immutable no-op: ``evaluate`` returns this on every bar that does not
# trip a trigger (the overwhelming majority), so the per-bar hot path never
# allocates a fresh decision.  Safe to share because the dataclass is frozen.
_NOOP_DECISION = GuardDecision()


class LossGuard:
    """Stateful loss-line guard shared by the backtester and paper trader.

    Usage per bar/cycle:
        decision = guard.evaluate(ts, marked_equity)
        if decision.flatten:
            <caller closes the book>
            guard.settle(post_flatten_equity)   # record the corrected equity
        scale = guard.risk_scale(intrabar_equity)   # throttle x cushion scaling
        if not guard.entries_blocked:
            <open new positions with `scale`>
    """

    def __init__(self, cfg: DailyBrakeConfig, initial_equity: float,
                 scaling: EquityScalingConfig | None = None):
        self.cfg = cfg
        self.scaling = scaling
        self.base = cfg.initial_balance or initial_equity
        self.brake_on = cfg.enabled and (cfg.daily_halt_loss > 0
                                         or cfg.daily_entry_halt_loss > 0
                                         or cfg.static_floor_loss > 0)
        self.throttle_on = (cfg.throttle_enabled
                            and cfg.throttle_floor_loss > cfg.throttle_start_loss)
        self.scaling_on = (scaling is not None and scaling.enabled
                           and scaling.max_scale > 1.0
                           and scaling.ramp_full_gain > scaling.ramp_start_gain)
        self._day = None
        self._day_open_equity = float(initial_equity)
        self._last_equity = float(initial_equity)
        self.halted_today = False
        self.entry_halted_today = False
        self.stopped = False
        self.halt_days = 0

    # ── responsive floor throttle ────────────────────────────────────────────
    def throttle_scale(self, equity: float) -> float:
        """De-risking multiplier in ``[throttle_min_scale, 1.0]``: 1.0 above
        ``throttle_start_loss`` of loss-from-initial, ramping linearly down to
        ``throttle_min_scale`` at ``throttle_floor_loss``.  Causal: uses only the
        supplied equity vs the static base."""
        cfg = self.cfg
        if not self.throttle_on or equity <= 0:
            return 1.0
        loss = (self.base - equity) / self.base
        frac = (cfg.throttle_floor_loss - loss) / (cfg.throttle_floor_loss - cfg.throttle_start_loss)
        frac = max(0.0, min(1.0, frac))
        return cfg.throttle_min_scale + (1.0 - cfg.throttle_min_scale) * frac

    # ── cushion-based upside scaling (CPPI; see EquityScalingConfig) ─────────
    def risk_scale(self, equity: float) -> float:
        """The full risk multiplier for this bar/cycle: the floor throttle's
        de-risking below/near the base, times the cushion ramp above it.

        Above the base the multiplier ramps linearly from 1.0 at
        ``ramp_start_gain`` to ``max_scale`` at ``ramp_full_gain`` — but is
        always capped by ``max_scale * base / equity``, which holds DOLLAR
        risk (scale x equity) at or under ``max_scale`` x the base dial: the
        venue's daily loss line is fixed dollars of initial, so dollar risk
        must plateau no matter how large the cushion grows.  With scaling
        disabled this is exactly ``throttle_scale`` (byte-identical default).
        Causal: reads only the supplied equity vs the static base."""
        scale = self.throttle_scale(equity)
        if not self.scaling_on or equity <= self.base:
            return scale
        s = self.scaling
        gain = (equity - self.base) / self.base
        frac = (gain - s.ramp_start_gain) / (s.ramp_full_gain - s.ramp_start_gain)
        frac = max(0.0, min(1.0, frac))
        ramp = 1.0 + (s.max_scale - 1.0) * frac
        # dollar_cap > 1 exactly while equity < max_scale*base, so a plain min
        # ramps first, then freezes dollar risk (the multiplier legitimately
        # falls below 1.0 on a very large account — fixed dollars, smaller %).
        dollar_cap = s.max_scale * self.base / equity
        return scale * min(ramp, dollar_cap)

    # ── daily brake + static floor ───────────────────────────────────────────
    @property
    def entries_blocked(self) -> bool:
        """True while a daily halt, a soft daily entry cutoff, or a permanent
        stop forbids new entries."""
        return self.stopped or self.halted_today or self.entry_halted_today

    @property
    def block_reason(self) -> str:
        """Ledger reason for a blocked entry: the permanent static-floor stop
        takes precedence over a daily halt, which takes precedence over the soft
        entry cutoff; "" when entries are allowed.  Owning this here keeps the
        BLOCKED_BRAKE vocabulary out of every caller."""
        if self.stopped:
            return "static_floor_stop"
        if self.halted_today:
            return "daily_brake_halt"
        if self.entry_halted_today:
            return "daily_entry_halt"
        return ""

    def evaluate(self, ts, equity: float) -> GuardDecision:
        """Evaluate the loss lines on this bar's marked *equity*.  Rolls the UTC
        day (the carried-in equity is the prior bar's close), then trips the
        static floor (permanent stop) or the daily brake (halt for the day).
        Returns whether the caller must flatten the book now."""
        if not self.brake_on:
            return _NOOP_DECISION
        cfg = self.cfg
        day = pd.Timestamp(ts).floor("D")
        if day != self._day:
            self._day = day
            self._day_open_equity = self._last_equity
            self.halted_today = False
            self.entry_halted_today = False
        self._last_equity = equity
        if (not self.stopped and cfg.static_floor_loss > 0
                and equity <= self.base * (1.0 - cfg.static_floor_loss)):
            self.stopped = True
            return GuardDecision(flatten=True, reason="static_floor_stop")
        # Daily-threshold reference: with cushion scaling on, anchor the daily
        # fractions to min(day-open, initial) DOLLARS — the venue's daily line
        # is a fixed dollar amount of initial, so a fraction of a grown
        # day-open equity would drift past it (at day-open >= initial/(1-f)
        # the halt fires only after the real line is already breached).
        # Without scaling the reference is the day-open equity, byte-identical
        # to the historical behavior (harvested accounts sit near initial).
        ref = (min(self._day_open_equity, self.base) if self.scaling_on
               else self._day_open_equity)
        if (not self.stopped and not self.halted_today and cfg.daily_halt_loss > 0
                and equity <= self._day_open_equity - ref * cfg.daily_halt_loss):
            self.halted_today = True
            self.halt_days += 1
            return GuardDecision(flatten=True, reason="daily_brake_halt")
        # Soft daily entry cutoff: past this intraday loss the day is a
        # write-off for NEW risk, but the surviving book keeps working its
        # stops/targets -- no flatten, so the decision stays a no-op.
        if (not self.stopped and not self.entry_halted_today
                and cfg.daily_entry_halt_loss > 0
                and equity <= self._day_open_equity - ref * cfg.daily_entry_halt_loss):
            self.entry_halted_today = True
        return _NOOP_DECISION

    def settle(self, equity: float) -> None:
        """Record *equity* as this bar's final value after a flatten, so the next
        UTC-day open uses the true carried-in equity (mirrors the backtest's
        rewrite of the bar's recorded equity once positions are force-closed)."""
        self._last_equity = equity

    # ── persistence (live restarts must not re-arm after a permanent stop) ────
    def state_dict(self) -> dict:
        return {
            "day": self._day.isoformat() if self._day is not None else None,
            "day_open_equity": self._day_open_equity,
            "last_equity": self._last_equity,
            "halted_today": self.halted_today,
            "entry_halted_today": self.entry_halted_today,
            "stopped": self.stopped,
            "halt_days": self.halt_days,
        }

    def load_state(self, state: dict) -> None:
        day = state.get("day")
        self._day = pd.Timestamp(day) if day else None
        self._day_open_equity = float(state.get("day_open_equity", self._day_open_equity))
        self._last_equity = float(state.get("last_equity", self._last_equity))
        self.halted_today = bool(state.get("halted_today", False))
        self.entry_halted_today = bool(state.get("entry_halted_today", False))
        self.stopped = bool(state.get("stopped", False))
        self.halt_days = int(state.get("halt_days", 0))
