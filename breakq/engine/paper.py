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

from ..config import EngineConfig
from ..execution import BarView, ExecutionSimulator, Portfolio
from ..timeframes import tf_seconds
from .scanner import Scanner

log = logging.getLogger(__name__)


class PaperTrader:
    def __init__(self, scanner: Scanner, cfg: EngineConfig, store=None,
                 initial_equity: float | None = None, console: Console | None = None):
        self.scanner = scanner
        self.cfg = cfg
        self.store = store
        self.console = console or Console()
        self.sim = ExecutionSimulator(cfg.execution, cfg.risk)
        cash = initial_equity if initial_equity is not None else cfg.backtest.initial_equity
        self.portfolio = Portfolio(cash, tf_seconds(cfg.scan.timeframe))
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
                trades = self.sim.manage_bar(self.portfolio, pos, bar)
                for trade in trades:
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
                continue
            if len(self.portfolio.positions) >= self.cfg.risk.max_open_positions:
                break
            ref = last_price.get(sig.symbol, sig.entry)
            equity = self.portfolio.equity(last_price)
            pos = self.sim.open_from_signal(self.portfolio, sig, ref, sig.ts, equity)
            if pos is not None:
                pos.last_managed_ts = frames[sig.symbol].index[-1]
                self.console.print(
                    f"[bold]OPEN[/bold] {pos.direction} {pos.symbol} qty {pos.qty:,.6g} "
                    f"@ {pos.entry_price:,.6g} stop {pos.stop:,.6g} "
                    f"({sig.strategy}, score {sig.score:.0f})"
                )

        self._persist()
        self._print_status(last_price)

    def _print_status(self, last_price: dict) -> None:
        equity = self.portfolio.equity(last_price)
        table = Table(title=f"Paper portfolio - equity {equity:,.2f} (cash {self.portfolio.cash:,.2f})")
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
                return
            time.sleep(max(1.0, poll - (time.time() - started)))
