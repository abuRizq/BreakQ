"""Live paper trader: scanner + execution simulator on real-time bars.

Each cycle it (1) scans for new signals, (2) replays every newly closed bar
through the position manager (stops/targets/trailing), and (3) opens
positions for fresh signals at the latest closed bar's close plus adverse
slippage (an approximation of the next bar's open, stated explicitly).
State survives restarts via the SQLite store.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from rich.console import Console
from rich.table import Table

from breakq.shared.config import EngineConfig
from breakq.domain.execution import BarView, ExecutionSimulator, Portfolio
from breakq.domain.risk import AutoWithdraw, LossGuard
from breakq.domain.telemetry.snapshot import (
    build_blocked_update,
    build_filled_update,
    build_terminal_update,
    build_tp1_update,
    build_trailing_update,
)
from breakq.domain.telemetry import NullLedgerWriter
from breakq.shared.timeframes import tf_seconds
from .cadence import MAX_RESCANS_PER_BAR, RESCAN, CycleScheduler, sleep_until
from .scanner import Scanner

log = logging.getLogger(__name__)


class PaperTrader:
    def __init__(self, scanner: Scanner, cfg: EngineConfig, store=None,
                 initial_equity: float | None = None, console: Console | None = None,
                 ledger=None):
        self.scanner = scanner
        self.cfg = cfg
        self.store = store
        self.console = console or Console()
        self.ledger = ledger or NullLedgerWriter()
        self.sim = ExecutionSimulator(cfg.execution, cfg.risk)
        cash = initial_equity if initial_equity is not None else cfg.backtest.initial_equity
        aw_cfg = cfg.risk.auto_withdraw
        base = aw_cfg.base_capital or cash
        self.auto_withdraw = AutoWithdraw(aw_cfg.enabled, base)
        self.portfolio = Portfolio(cash, tf_seconds(cfg.scan.timeframe),
                                   futures=cfg.execution.futures)
        # FTMO mechanical loss guard — the SAME component the backtester drives,
        # so a live funded account gets the prop-firm loss-line protection the
        # book is validated against (off by default).  NOTE: the paper trader runs
        # no PortfolioGovernor, so the throttle here de-risks position SIZE only;
        # the backtest additionally scales the governor heat cap by the same factor.
        self.guard = LossGuard(cfg.risk.daily_brake, cash,
                               scaling=cfg.risk.equity_scaling)
        if store is not None and initial_equity is None:
            saved_cash = store.kv_get("paper_cash")
            if saved_cash is not None:
                self.portfolio.cash = float(saved_cash)
            for pos in store.load_positions():
                self.portfolio.restore_position(pos)
            if self.portfolio.positions:
                log.info("restored %d open paper positions", len(self.portfolio.positions))
            # A permanent static-floor stop must survive a restart, never re-arm.
            saved_brake = store.kv_get("paper_brake")
            if saved_brake:
                self.guard.load_state(json.loads(saved_brake))

    def _persist(self) -> None:
        if self.store is None:
            return
        self.store.save_positions(list(self.portfolio.positions.values()))
        self.store.kv_set("paper_cash", repr(self.portfolio.cash))
        self.store.kv_set("paper_brake", json.dumps(self.guard.state_dict()))

    @staticmethod
    def _bar_from_row(ts, row) -> BarView:
        """Build a BarView from a (ts, OHLCV+ATR) dataframe row."""
        return BarView(
            ts=ts, open=float(row["open"]), high=float(row["high"]),
            low=float(row["low"]), close=float(row["close"]),
            volume=float(row["volume"]), atr=float(row["atr"]),
        )

    def _flatten(self, last_price: dict, frames: dict, when, reason="daily_brake") -> None:
        """Force-close every open position at the latest bar (taker exit) when the
        loss guard trips.  Flatten exits are ordinary trades, so the accounting
        identity is preserved (mirrors the backtester's brake flatten)."""
        for sym, pos in list(self.portfolio.positions.items()):
            ref = last_price.get(sym, pos.entry_price)
            fdf = frames.get(sym)
            bar = None
            if fdf is not None and len(fdf):
                bar = self._bar_from_row(fdf.index[-1], fdf.iloc[-1])
            trade = self.sim.close_full(self.portfolio, pos, ref, bar, when, reason)
            if trade:
                if self.store is not None:
                    self.store.insert_trade(trade)
                if pos.signal_id:
                    self.ledger.write(build_terminal_update(pos.signal_id, pos, trade))
                self.console.print(
                    f"[bold red]BRAKE-FLATTEN[/bold red] {trade.direction} "
                    f"{trade.symbol} pnl {trade.pnl:,.2f}"
                )

    def step(self, *, sync_to_bar: bool = False) -> None:
        # The kwarg is only passed when syncing so scanner stand-ins keep working.
        signals = (self.scanner.scan_once(sync_to_bar=True) if sync_to_bar
                   else self.scanner.scan_once())
        frames = self.scanner.last_frames
        last_price = {sym: float(f["close"].iloc[-1]) for sym, f in frames.items()}

        # 1) manage open positions over newly closed bars
        for sym, pos in list(self.portfolio.positions.items()):
            fdf = frames.get(sym)
            if fdf is None:
                continue
            since = pos.last_managed_ts or pos.entry_ts
            new_bars = fdf[fdf.index > since]
            for ts, row in new_bars.iterrows():
                bar = self._bar_from_row(ts, row)
                old_tp1 = pos.tp1_done
                old_stop = pos.stop
                trades = self.sim.manage_bar(self.portfolio, pos, bar)
                # HOOK 3: TP1_HIT detection
                if pos.tp1_done and not old_tp1 and pos.signal_id:
                    self.ledger.write(build_tp1_update(pos.signal_id, bar.ts))
                # HOOK 3: TRAILING detection (first ratchet only)
                if (pos.stop != old_stop and pos.tp1_done
                        and pos.signal_id and not pos._trailing_emitted
                        and sym in self.portfolio.positions):
                    pos._trailing_emitted = True
                    self.ledger.write(build_trailing_update(pos.signal_id, bar.ts))
                # HOOK 4: Terminal exit
                for trade in trades:
                    if pos.signal_id:
                        self.ledger.write(build_terminal_update(
                            pos.signal_id, pos, trade,
                        ))
                    # Auto-withdraw: physically deduct excess above base_capital
                    withdrawn = self.auto_withdraw.maybe_withdraw(
                        self.portfolio, self.portfolio.equity(last_price),
                        ts=trade.exit_ts,
                    )
                    if withdrawn > 0:
                        self.console.print(
                            f"[bold yellow]WITHDRAW[/bold yellow] {withdrawn:,.2f} "
                            f"(equity was above base {self.auto_withdraw.base_capital:,.2f})"
                        )
                    if self.store is not None:
                        self.store.insert_trade(trade)
                    self.console.print(
                        f"[bold]{'WIN' if trade.pnl > 0 else 'LOSS'}[/bold] closed "
                        f"{trade.direction} {trade.symbol} ({trade.reason}) "
                        f"pnl {trade.pnl:,.2f} ({trade.r_multiple:+.2f}R)"
                    )
                if sym not in self.portfolio.positions:
                    break

        # 1.5) FTMO loss guard: evaluate on the freshly marked equity. A daily or
        #      static breach flattens the book and halts new entries (the static
        #      floor is a permanent stop that survives restarts).
        if frames:
            now_ts = max(f.index[-1] for f in frames.values())
            decision = self.guard.evaluate(now_ts, self.portfolio.equity(last_price))
            if decision.flatten:
                self._flatten(last_price, frames, now_ts, decision.reason)
                self.guard.settle(self.portfolio.equity(last_price))
                self.console.print(
                    f"[bold red]LOSS GUARD[/bold red] {decision.reason}: book "
                    f"flattened, new entries halted"
                )

        # 2) open positions from fresh signals
        for sig in sorted(signals, key=lambda s: -s.score):
            if self.guard.entries_blocked:
                # HOOK 2: BLOCKED_BRAKE (daily halt or permanent static-floor stop)
                self.ledger.write(build_blocked_update(
                    sig.signal_id, "BLOCKED_BRAKE", self.guard.block_reason, sig.ts,
                ))
                continue
            if sig.symbol in self.portfolio.positions:
                # HOOK 2: BLOCKED_DUPLICATE
                self.ledger.write(build_blocked_update(
                    sig.signal_id, "BLOCKED_DUPLICATE",
                    "symbol_in_positions", sig.ts,
                ))
                continue
            if len(self.portfolio.positions) >= self.cfg.risk.max_open_positions:
                # HOOK 2: BLOCKED_LIMIT
                self.ledger.write(build_blocked_update(
                    sig.signal_id, "BLOCKED_LIMIT",
                    "max_open_positions_reached", sig.ts,
                ))
                break
            ref = last_price.get(sig.symbol, sig.entry)
            equity = self.portfolio.equity(last_price)
            scale = self.guard.risk_scale(equity)
            scale *= float(self.cfg.risk.strategy_risk_scale.get(sig.strategy, 1.0))
            pos = self.sim.open_from_signal(self.portfolio, sig, ref, sig.ts, equity,
                                            scale=scale)
            if pos is not None:
                pos.signal_id = sig.signal_id
                pos.last_managed_ts = frames[sig.symbol].index[-1]
                # HOOK 3: FILLED
                self.ledger.write(build_filled_update(
                    sig.signal_id, pos, pos.entry_price,
                    equity, self.cfg.execution, sig.ts,
                ))
                self.console.print(
                    f"[bold]OPEN[/bold] {pos.direction} {pos.symbol} qty {pos.qty:,.6g} "
                    f"@ {pos.entry_price:,.6g} stop {pos.stop:,.6g} "
                    f"({sig.strategy}, score {sig.score:.0f})"
                )
            else:
                # HOOK 2: BLOCKED_SIZING
                self.ledger.write(build_blocked_update(
                    sig.signal_id, "BLOCKED_SIZING",
                    "position_size_zero_or_gap", sig.ts,
                ))

        self.ledger.flush()
        self._persist()
        self._print_status(last_price)

    def _print_status(self, last_price: dict) -> None:
        equity = self.portfolio.equity(last_price)
        withdrawn = self.portfolio.total_withdrawn
        title = f"Paper portfolio - equity {equity:,.2f} (cash {self.portfolio.cash:,.2f})"
        if withdrawn > 0:
            title += f" | withdrawn {withdrawn:,.2f}"
        table = Table(title=title)
        for col in ("symbol", "dir", "qty", "entry", "stop", "last", "uPnL", "strategy"):
            table.add_column(col)
        for sym, pos in self.portfolio.positions.items():
            px = last_price.get(sym, pos.entry_price)
            upnl = pos.sign * pos.qty * (px - pos.entry_price)
            table.add_row(
                sym, pos.direction, f"{pos.qty:,.6g}", f"{pos.entry_price:,.6g}",
                f"{pos.stop:,.6g}", f"{px:,.6g}", f"{upnl:,.2f}", pos.strategy,
            )
        self.console.print(table)

    def run(self, poll_seconds: int | None = None, once: bool = False) -> None:
        """Continuous paper trading.  Bar-aligned by default: positions only
        change on closed bars, so one full cycle per bar close (+grace) is the
        complete cadence — with early rescans while laggard symbols persist and
        exponential backoff on errors.  An explicit *poll_seconds* (the CLI
        --poll) forces the legacy fixed-interval loop."""
        align = self.cfg.scan.align_to_bar and not poll_seconds
        sched = CycleScheduler(
            self.cfg.scan.timeframe, align=align,
            grace_s=self.cfg.scan.bar_close_grace_s,
            poll_s=poll_seconds or self.cfg.scan.poll_seconds,
            offset_fn=lambda: getattr(self.scanner.provider, "clock_offset_s", 0.0)
            if getattr(self.scanner, "provider", None) is not None else 0.0)
        errors = 0
        rescans = 0
        while True:
            started = datetime.now(timezone.utc)
            try:
                self.step(sync_to_bar=align)
                errors = 0
            except Exception:  # noqa: BLE001 - the loop must survive transient errors
                errors += 1
                log.exception("paper cycle failed (%d consecutive)", errors)
                if once:
                    # A one-shot run is a diagnostic/scripted probe: surface the
                    # failure (non-zero exit / JSON error envelope) instead of
                    # masking it. The continuous loop keeps surviving below.
                    raise
                time.sleep(sched.backoff_s(errors))
                continue
            if once:
                return
            laggards = getattr(self.scanner, "last_laggards", None)
            want_rescan = bool(laggards) and rescans < MAX_RESCANS_PER_BAR
            anchor = datetime.now(timezone.utc) if align else started
            wake, kind = sched.next_wake(anchor, rescan=want_rescan)
            rescans = rescans + 1 if kind == RESCAN else 0
            log.info("next paper cycle at %s (%s)",
                     wake.strftime("%Y-%m-%d %H:%M:%S UTC"),
                     "laggard rescan" if kind == RESCAN else
                     ("bar close + grace" if align else "fixed poll"))
            sleep_until(wake)
