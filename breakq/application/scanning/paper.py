"""Live paper trader: scanner + execution simulator on real-time bars.

Each cycle it (1) scans for new signals, (2) replays every newly closed bar
through the position manager (stops/targets/trailing), and (3) opens
positions for fresh signals at the latest closed bar's close plus adverse
slippage (an approximation of the next bar's open, stated explicitly).
State survives restarts via the SQLite store.
"""
from __future__ import annotations

import logging
import time

from rich.console import Console
from rich.table import Table

from breakq.shared.config import EngineConfig
from breakq.domain.execution import BarView, ExecutionSimulator, Portfolio
from breakq.domain.risk import AutoWithdraw
from breakq.domain.telemetry.snapshot import (
    build_blocked_update,
    build_filled_update,
    build_terminal_update,
    build_tp1_update,
    build_trailing_update,
)
from breakq.domain.telemetry import NullLedgerWriter
from breakq.shared.timeframes import tf_seconds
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
        if store is not None and initial_equity is None:
            saved_cash = store.kv_get("paper_cash")
            if saved_cash is not None:
                self.portfolio.cash = float(saved_cash)
            for pos in store.load_positions():
                self.portfolio.restore_position(pos)
            if self.portfolio.positions:
                log.info("restored %d open paper positions", len(self.portfolio.positions))

    def _persist(self) -> None:
        if self.store is None:
            return
        self.store.save_positions(list(self.portfolio.positions.values()))
        self.store.kv_set("paper_cash", repr(self.portfolio.cash))

    def step(self) -> None:
        signals = self.scanner.scan_once()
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
                bar = BarView(
                    ts=ts, open=float(row["open"]), high=float(row["high"]),
                    low=float(row["low"]), close=float(row["close"]),
                    volume=float(row["volume"]), atr=float(row["atr"]),
                )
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

        # 2) open positions from fresh signals
        for sig in sorted(signals, key=lambda s: -s.score):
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
            pos = self.sim.open_from_signal(self.portfolio, sig, ref, sig.ts, equity)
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
        poll = poll_seconds or self.cfg.scan.poll_seconds
        while True:
            started = time.time()
            try:
                self.step()
            except Exception:  # noqa: BLE001 - the loop must survive transient errors
                log.exception("paper cycle failed")
                if once:
                    # A one-shot run is a diagnostic/scripted probe: surface the
                    # failure (non-zero exit / JSON error envelope) instead of
                    # masking it. The continuous loop keeps surviving below.
                    raise
            if once:
                return
            time.sleep(max(1.0, poll - (time.time() - started)))
