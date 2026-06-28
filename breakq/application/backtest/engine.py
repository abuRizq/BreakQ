"""Event-driven, portfolio-level backtester.

Lookahead discipline:
  * every strategy mask at bar i uses information from bars <= i only
    (covered by tests);
  * a signal fired on the close of bar i is filled at the OPEN of bar i+1,
    with adverse slippage;
  * the entry bar itself is then managed (a stop can trigger the same bar);
  * stop checked before targets when both lie inside one bar (conservative).
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from breakq.shared.config import EngineConfig
from breakq.domain.execution import BarView, ExecutionSimulator, Portfolio
from breakq.domain.fundamentals import NullFundamentalGate
from breakq.domain.telemetry.snapshot import (
    build_blocked_update,
    build_filled_update,
    build_signal_row,
    build_terminal_update,
    build_tp1_update,
    build_trailing_update,
)
from breakq.domain.telemetry import NullLedgerWriter
from breakq.domain.models import Signal, Trade
from breakq.domain.risk import AutoWithdraw, PortfolioGovernor
from breakq.domain.signals import build_signal, enrich, rs_rank
from breakq.domain.signals.scoring import rs_component
from breakq.shared.timeframes import bars_per_year, tf_seconds
from .metrics import compute_metrics

log = logging.getLogger(__name__)


@dataclass
class BacktestResult:
    equity: pd.Series
    trades: list
    metrics: dict
    signals_total: int
    signals_dropped: int


class _SymbolData:
    """Numpy-backed bar access for the event loop."""

    def __init__(self, fdf: pd.DataFrame):
        self.index = fdf.index
        self.o = fdf["open"].to_numpy(dtype=float)
        self.h = fdf["high"].to_numpy(dtype=float)
        self.l = fdf["low"].to_numpy(dtype=float)
        self.c = fdf["close"].to_numpy(dtype=float)
        self.v = fdf["volume"].to_numpy(dtype=float)
        self.atr = fdf["atr"].to_numpy(dtype=float)
        # Median ATR over the available history — the TCA volatility proxy's
        # denominator.  A scalar per symbol (not forward-looking for the relative
        # *ratio*: it normalizes a current spike against the symbol's typical
        # range; the impact cost is a friction estimate, never a trade signal).
        med = float(np.nanmedian(self.atr)) if self.atr.size else float("nan")
        self.median_atr = med
        self.pos = {ts: i for i, ts in enumerate(fdf.index)}

    def bar(self, i: int) -> BarView:
        return BarView(
            ts=self.index[i], open=self.o[i], high=self.h[i], low=self.l[i],
            close=self.c[i], volume=self.v[i], atr=self.atr[i],
            median_atr=self.median_atr,
        )


class Backtester:
    def __init__(self, strategies: list, cfg: EngineConfig, calendar: str = "crypto",
                 ledger=None, fundamentals=None):
        self.strategies = strategies
        self.cfg = cfg
        self.calendar = calendar
        self.ledger = ledger or NullLedgerWriter()
        self.fundamentals = fundamentals or NullFundamentalGate()
        self.sim = ExecutionSimulator(cfg.execution, cfg.risk)
        aw_cfg = cfg.risk.auto_withdraw
        base = aw_cfg.base_capital or cfg.backtest.initial_equity
        self.auto_withdraw = AutoWithdraw(aw_cfg.enabled, base)

    def _collect_signals(self, frames: dict[str, pd.DataFrame],
                         ranks: pd.DataFrame, timeframe: str) -> tuple[dict, int]:
        cfg = self.cfg
        warmup = int(cfg.backtest.warmup_bars)
        events: dict = {}
        total = 0
        universe_size = len(frames)
        for sym, fdf in frames.items():
            atr_arr = fdf["atr"].to_numpy(dtype=float)
            for strat in self.strategies:
                if sym in getattr(strat, "exclude_symbols", set()):
                    continue
                long_mask, short_mask, fdf = strat.compute(fdf)
                for direction, mask in (("long", long_mask), ("short", short_mask)):
                    if direction == "short" and not cfg.risk.allow_short:
                        continue
                    m = mask.to_numpy(dtype=bool).copy()
                    m[: min(warmup, len(m))] = False
                    for i in np.flatnonzero(m):
                        i = int(i)
                        if not (math.isfinite(atr_arr[i]) and atr_arr[i] > 0):
                            continue
                        comps = strat.components(fdf, i, direction)
                        rs_val = rs_component(ranks, sym, fdf.index[i], direction)
                        comps["rs"] = rs_val
                        decision = self.fundamentals.evaluate(sym, direction, fdf.index[i])
                        fund_snap = decision.to_snapshot() if self.fundamentals.enabled else None
                        if decision.component is not None:
                            comps["news"] = decision.component
                        sig = build_signal(
                            sym, timeframe, strat.name, direction, fdf, i,
                            comps, cfg.risk, cfg.score_weights,
                        )
                        if not decision.allowed:
                            # HOOK 1: Write VETOED signal row (fundamental/news veto)
                            if cfg.ledger.include_vetoed:
                                row = build_signal_row(
                                    sig, fdf, i, comps, cfg.score_weights,
                                    rs_val, universe_size, "VETOED",
                                    cfg.risk, veto_reason=decision.reason,
                                    fundamentals=fund_snap,
                                )
                                self.ledger.write(row)
                            continue
                        if sig.score < cfg.risk.min_score:
                            # HOOK 1: Write VETOED signal row
                            if cfg.ledger.include_vetoed:
                                row = build_signal_row(
                                    sig, fdf, i, comps, cfg.score_weights,
                                    rs_val, universe_size, "VETOED",
                                    cfg.risk, veto_reason="below_min_score",
                                    fundamentals=fund_snap,
                                )
                                self.ledger.write(row)
                            continue
                        # HOOK 1: Write QUALIFIED signal row
                        row = build_signal_row(
                            sig, fdf, i, comps, cfg.score_weights,
                            rs_val, universe_size, "QUALIFIED", cfg.risk,
                            fundamentals=fund_snap,
                        )
                        self.ledger.write(row)
                        events.setdefault(fdf.index[i], []).append(sig)
                        total += 1
        return events, total

    def run(self, data: dict[str, pd.DataFrame], timeframe: str) -> BacktestResult:
        cfg = self.cfg
        frames = {sym: enrich(df) for sym, df in data.items()}

        # ── Date-range slicing ────────────────────────────────────────────────
        # Apply start_date / end_date if configured.  The data layer may have
        # already filtered by these bounds (Binance range fetch), but we also
        # enforce it here so that all providers behave identically.
        start_ts = None
        end_ts = None
        if cfg.backtest.start_date:
            start_ts = pd.Timestamp(cfg.backtest.start_date, tz="UTC")
        if cfg.backtest.end_date:
            # end_date is *inclusive*, so advance to end of the day
            end_ts = pd.Timestamp(cfg.backtest.end_date, tz="UTC") + pd.Timedelta(days=1)

        if start_ts is not None or end_ts is not None:
            sliced: dict[str, pd.DataFrame] = {}
            for sym, fdf in frames.items():
                idx = fdf.index
                mask = pd.Series(True, index=idx)
                if start_ts is not None:
                    mask &= idx >= start_ts
                if end_ts is not None:
                    mask &= idx < end_ts
                fdf_sliced = fdf.loc[mask]
                if len(fdf_sliced) <= cfg.backtest.warmup_bars + 10:
                    log.warning(
                        "engine: %s has only %d bars after date-range slice; skipping",
                        sym, len(fdf_sliced),
                    )
                    continue
                sliced[sym] = fdf_sliced
            frames = sliced
            if not frames:
                log.error("engine: no symbols have sufficient data in the requested date range")
                return BacktestResult(
                    equity=pd.Series(dtype=float),
                    trades=[],
                    metrics={},
                    signals_total=0,
                    signals_dropped=0,
                )
        # ─────────────────────────────────────────────────────────────────────

        ranks = rs_rank(frames)
        events, n_signals = self._collect_signals(frames, ranks, timeframe)
        log.info("collected %d qualifying signals across %d symbols", n_signals, len(frames))

        governor = PortfolioGovernor(cfg.risk, frames)
        sd = {sym: _SymbolData(fdf) for sym, fdf in frames.items()}
        timeline = sorted(set().union(*(set(d.index) for d in sd.values())))

        portfolio = Portfolio(cfg.backtest.initial_equity, tf_seconds(timeframe),
                              futures=cfg.execution.futures)
        pending: dict[str, Signal] = {}
        last_price: dict[str, float] = {}
        eq_vals: list[float] = []
        dropped = 0

        # ── FTMO-style mechanical loss guard (off by default) ────────────────
        # A tail backstop that flattens the book + halts entries before a daily
        # or static loss line is touched.  Evaluated on each marked bar using
        # only that bar's equity (no future bars => no-lookahead preserved).
        db = cfg.risk.daily_brake
        brake_on = db.enabled and (db.daily_halt_loss > 0 or db.static_floor_loss > 0)
        brake_base = db.initial_balance or cfg.backtest.initial_equity
        throttle_on = (db.throttle_enabled and db.throttle_floor_loss > db.throttle_start_loss)

        def _throttle_scale(eq_now: float) -> float:
            """Responsive floor-throttle: 1.0 above ``throttle_start_loss`` of
            loss-from-initial, ramping linearly down to ``throttle_min_scale`` at
            ``throttle_floor_loss``.  De-risks a fresh account as it nears the
            static base floor (causal: uses only the current marked equity)."""
            if not throttle_on or eq_now <= 0:
                return 1.0
            loss = (brake_base - eq_now) / brake_base
            if loss <= db.throttle_start_loss:
                return 1.0
            if loss >= db.throttle_floor_loss:
                return db.throttle_min_scale
            frac = (db.throttle_floor_loss - loss) / (db.throttle_floor_loss - db.throttle_start_loss)
            return db.throttle_min_scale + (1.0 - db.throttle_min_scale) * frac
        current_day = None            # UTC day currently in progress
        day_open_equity = cfg.backtest.initial_equity
        halted_today = False          # daily brake tripped: no new entries this UTC day
        stopped = False               # static floor tripped: no new entries for the rest of the run
        brake_halt_days = 0
        brake_stopped = False

        def _flatten(when):
            """Force-close every open position at *when*'s bar (taker exit)."""
            for fsym, fpos in list(portfolio.positions.items()):
                ref = last_price.get(fsym, fpos.entry_price)
                fd = sd.get(fsym)
                cur_bar = fd.bar(fd.pos[when]) if (fd is not None and when in fd.pos) else None
                px, imp = self.sim.exit_fill(fpos, ref, cur_bar, fpos.qty, liquidity="taker")
                trade = portfolio.close_partial(
                    fpos, fpos.qty, px, self.sim.fee(fpos.qty * px), when, "daily_brake", imp)
                if trade:
                    governor.record_exit(when, trade.pnl)
                    if fpos.signal_id:
                        self.ledger.write(build_terminal_update(fpos.signal_id, fpos, trade))

        for ts in timeline:
            for sym, d in sd.items():
                i = d.pos.get(ts)
                if i is None:
                    continue
                bar = d.bar(i)
                if sym in pending:
                    sig = pending.pop(sym)
                    equity_now = portfolio.equity(last_price)
                    throttle = _throttle_scale(equity_now)
                    heat_ok, heat_reason = governor.allow(sig, ts, portfolio.positions, equity_now, throttle)
                    if (sym not in portfolio.positions
                            and len(portfolio.positions) < cfg.risk.max_open_positions
                            and heat_ok
                            and not stopped and not halted_today):
                        pos = self.sim.open_from_signal(portfolio, sig, bar.open, ts, equity_now, bar, throttle)
                        if pos is None:
                            # HOOK 2: BLOCKED_SIZING
                            self.ledger.write(build_blocked_update(
                                sig.signal_id, "BLOCKED_SIZING",
                                "position_size_zero_or_gap", ts,
                            ))
                            dropped += 1
                        else:
                            # HOOK 3: FILLED (entry_price already carries TCA/static slippage)
                            pos.signal_id = sig.signal_id
                            self.ledger.write(build_filled_update(
                                sig.signal_id, pos, pos.entry_price,
                                equity_now, cfg.execution, ts,
                            ))
                    else:
                        # HOOK 2: BLOCKED (brake / duplicate / position limit / portfolio heat)
                        if stopped or halted_today:
                            state, reason = "BLOCKED_BRAKE", (
                                "static_floor_stop" if stopped else "daily_brake_halt")
                        elif sym in portfolio.positions:
                            state, reason = "BLOCKED_DUPLICATE", "symbol_in_positions"
                        elif len(portfolio.positions) >= cfg.risk.max_open_positions:
                            state, reason = "BLOCKED_LIMIT", "max_positions_reached"
                        else:
                            state, reason = "BLOCKED_HEAT", heat_reason
                        self.ledger.write(build_blocked_update(
                            sig.signal_id, state, reason, ts,
                        ))
                        dropped += 1
                pos = portfolio.positions.get(sym)
                if pos is not None:
                    old_tp1 = pos.tp1_done
                    old_stop = pos.stop
                    trades = self.sim.manage_bar(portfolio, pos, bar)
                    # HOOK 3: TP1_HIT detection
                    if pos.tp1_done and not old_tp1 and pos.signal_id:
                        self.ledger.write(build_tp1_update(pos.signal_id, bar.ts))
                    # HOOK 3: TRAILING detection (first ratchet only)
                    if (pos.stop != old_stop and pos.tp1_done
                            and pos.signal_id and not pos._trailing_emitted
                            and sym in portfolio.positions):
                        pos._trailing_emitted = True
                        self.ledger.write(build_trailing_update(pos.signal_id, bar.ts))
                    # HOOK 4: Terminal exit
                    for trade in trades:
                        governor.record_exit(bar.ts, trade.pnl)
                        if pos.signal_id:
                            self.ledger.write(build_terminal_update(
                                pos.signal_id, pos, trade,
                            ))
                    # Auto-withdraw: sweep equity above base once per exit batch
                    if trades and self.auto_withdraw.enabled:
                        self.auto_withdraw.maybe_withdraw(
                            portfolio, portfolio.equity(last_price), ts=bar.ts,
                        )
                last_price[sym] = bar.close

            eq_vals.append(portfolio.equity(last_price))

            # ── FTMO mechanical loss guard: evaluate on the freshly marked bar ──
            if brake_on:
                day = ts.floor("D")
                if day != current_day:
                    # New UTC day: the equity carried in is the prior bar's close.
                    current_day = day
                    day_open_equity = eq_vals[-2] if len(eq_vals) >= 2 else cfg.backtest.initial_equity
                    halted_today = False
                equity_now = eq_vals[-1]
                if (not stopped and db.static_floor_loss > 0
                        and equity_now <= brake_base * (1.0 - db.static_floor_loss)):
                    _flatten(ts)
                    eq_vals[-1] = portfolio.equity(last_price)
                    stopped = True
                    brake_stopped = True
                elif (not stopped and not halted_today and db.daily_halt_loss > 0
                        and equity_now <= day_open_equity * (1.0 - db.daily_halt_loss)):
                    _flatten(ts)
                    eq_vals[-1] = portfolio.equity(last_price)
                    halted_today = True
                    brake_halt_days += 1

            if stopped or halted_today:
                # Brake is active: drop any signals fired this bar (no new entries).
                for sig in events.get(ts, []):
                    self.ledger.write(build_blocked_update(
                        sig.signal_id, "BLOCKED_BRAKE",
                        "static_floor_stop" if stopped else "daily_brake_halt", ts,
                    ))
                    dropped += 1
                continue

            for sig in sorted(events.get(ts, []), key=lambda s: -s.score):
                if sig.symbol in portfolio.positions or sig.symbol in pending:
                    # HOOK 2: BLOCKED_DUPLICATE
                    self.ledger.write(build_blocked_update(
                        sig.signal_id, "BLOCKED_DUPLICATE",
                        "symbol_in_positions_or_pending", ts,
                    ))
                    dropped += 1
                    continue
                if len(portfolio.positions) + len(pending) >= cfg.risk.max_open_positions:
                    # HOOK 2: BLOCKED_LIMIT
                    self.ledger.write(build_blocked_update(
                        sig.signal_id, "BLOCKED_LIMIT",
                        "max_open_positions_reached", ts,
                    ))
                    dropped += 1
                    continue
                pending[sig.symbol] = sig

        # liquidate whatever is still open at the last seen price (taker exit)
        if timeline:
            last_ts = timeline[-1]
            for sym, pos in list(portfolio.positions.items()):
                ref = last_price.get(sym, pos.entry_price)
                d = sd.get(sym)
                last_bar = d.bar(d.pos[last_ts]) if d is not None and last_ts in d.pos else None
                px, imp = self.sim.exit_fill(pos, ref, last_bar, pos.qty, liquidity="taker")
                trade = portfolio.close_partial(pos, pos.qty, px, self.sim.fee(pos.qty * px),
                                                last_ts, "end_of_data", imp)
                if trade:
                    if self.auto_withdraw.enabled:
                        self.auto_withdraw.maybe_withdraw(
                            portfolio, portfolio.equity(last_price), ts=last_ts,
                        )
                    if pos.signal_id:
                        self.ledger.write(build_terminal_update(pos.signal_id, pos, trade))
            eq_vals[-1] = portfolio.equity(last_price)

        self.ledger.flush()

        equity = pd.Series(eq_vals, index=pd.DatetimeIndex(timeline), name="equity")
        total_withdrawn = portfolio.total_withdrawn
        metrics = compute_metrics(
            equity, portfolio.trades,
            bars_per_year(timeframe, self.calendar),
            total_withdrawn=total_withdrawn,
        )
        if self.auto_withdraw.enabled:
            metrics["auto_withdraw_enabled"] = True
            metrics["auto_withdraw_base_capital"] = self.auto_withdraw.base_capital
            metrics["auto_withdraw_total_harvested"] = round(total_withdrawn, 2)
            metrics["auto_withdraw_sweep_count"] = len(portfolio.withdrawals)
        if brake_on:
            metrics["daily_brake_enabled"] = True
            metrics["daily_brake_halt_days"] = brake_halt_days
            metrics["daily_brake_stopped"] = brake_stopped
        return BacktestResult(
            equity=equity, trades=portfolio.trades, metrics=metrics,
            signals_total=n_signals, signals_dropped=dropped,
        )
