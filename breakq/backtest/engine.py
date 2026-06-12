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

from ..config import EngineConfig
from ..execution import BarView, ExecutionSimulator, Portfolio
from ..models import Signal, Trade
from ..signals import build_signal, enrich, rs_rank
from ..signals.scoring import rs_component
from ..timeframes import bars_per_year, tf_seconds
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
        self.pos = {ts: i for i, ts in enumerate(fdf.index)}

    def bar(self, i: int) -> BarView:
        return BarView(
            ts=self.index[i], open=self.o[i], high=self.h[i], low=self.l[i],
            close=self.c[i], volume=self.v[i], atr=self.atr[i],
        )


class Backtester:
    def __init__(self, strategies: list, cfg: EngineConfig, calendar: str = "crypto"):
        self.strategies = strategies
        self.cfg = cfg
        self.calendar = calendar
        self.sim = ExecutionSimulator(cfg.execution, cfg.risk)

    def _collect_signals(self, frames: dict[str, pd.DataFrame],
                         ranks: pd.DataFrame, timeframe: str) -> tuple[dict, int]:
        cfg = self.cfg
        warmup = int(cfg.backtest.warmup_bars)
        events: dict = {}
        total = 0
        for sym, fdf in frames.items():
            atr_arr = fdf["atr"].to_numpy(dtype=float)
            for strat in self.strategies:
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
                        comps["rs"] = rs_component(ranks, sym, fdf.index[i], direction)
                        sig = build_signal(
                            sym, timeframe, strat.name, direction, fdf, i,
                            comps, cfg.risk, cfg.score_weights,
                        )
                        if sig.score < cfg.risk.min_score:
                            continue
                        events.setdefault(fdf.index[i], []).append(sig)
                        total += 1
        return events, total

    def run(self, data: dict[str, pd.DataFrame], timeframe: str) -> BacktestResult:
        cfg = self.cfg
        frames = {sym: enrich(df) for sym, df in data.items()}
        ranks = rs_rank(frames)
        events, n_signals = self._collect_signals(frames, ranks, timeframe)
        log.info("collected %d qualifying signals across %d symbols", n_signals, len(frames))

        sd = {sym: _SymbolData(fdf) for sym, fdf in frames.items()}
        timeline = sorted(set().union(*(set(d.index) for d in sd.values())))

        portfolio = Portfolio(cfg.backtest.initial_equity, tf_seconds(timeframe))
        pending: dict[str, Signal] = {}
        last_price: dict[str, float] = {}
        eq_vals: list[float] = []
        dropped = 0

        for ts in timeline:
            for sym, d in sd.items():
                i = d.pos.get(ts)
                if i is None:
                    continue
                bar = d.bar(i)
                if sym in pending:
                    sig = pending.pop(sym)
                    if sym not in portfolio.positions and len(portfolio.positions) < cfg.risk.max_open_positions:
                        equity_now = portfolio.equity(last_price)
                        if self.sim.open_from_signal(portfolio, sig, bar.open, ts, equity_now) is None:
                            dropped += 1
                    else:
                        dropped += 1
                pos = portfolio.positions.get(sym)
                if pos is not None:
                    self.sim.manage_bar(portfolio, pos, bar)
                last_price[sym] = bar.close

            eq_vals.append(portfolio.equity(last_price))

            for sig in sorted(events.get(ts, []), key=lambda s: -s.score):
                if sig.symbol in portfolio.positions or sig.symbol in pending:
                    dropped += 1
                    continue
                if len(portfolio.positions) + len(pending) >= cfg.risk.max_open_positions:
                    dropped += 1
                    continue
                pending[sig.symbol] = sig

        # liquidate whatever is still open at the last seen price
        if timeline:
            last_ts = timeline[-1]
            for sym, pos in list(portfolio.positions.items()):
                px = last_price.get(sym, pos.entry_price) * (1.0 - pos.sign * self.sim.slip)
                portfolio.close_partial(pos, pos.qty, px, self.sim.fee(pos.qty * px), last_ts, "end_of_data")
            eq_vals[-1] = portfolio.equity(last_price)

        equity = pd.Series(eq_vals, index=pd.DatetimeIndex(timeline), name="equity")
        metrics = compute_metrics(equity, portfolio.trades, bars_per_year(timeframe, self.calendar))
        return BacktestResult(
            equity=equity, trades=portfolio.trades, metrics=metrics,
            signals_total=n_signals, signals_dropped=dropped,
        )
