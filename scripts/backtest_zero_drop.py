"""backtest_zero_drop.py — TEMPORARY EXPERIMENT, not a validated engine mode.

Answers "what happens if literally every qualified signal becomes a trade?"
by re-running the production signal pipeline but bypassing every
*portfolio-level admission gate* the real ``Backtester`` applies:

  * BLOCKED_DUPLICATE (one position per symbol)   -> each overlapping signal
    on the same instrument gets its own internal "slot" (e.g. ``BTCUSD#0``,
    ``BTCUSD#1``, ...) so it never collides with an already-open position on
    that symbol. Slots share the real symbol's price series but are sized
    and managed as fully independent positions.
  * BLOCKED_LIMIT   (risk.max_open_positions)      -> not enforced.
  * BLOCKED_HEAT    (the correlation heat governor) -> not evaluated at all.
  * BLOCKED_BRAKE   (risk.daily_brake)              -> not evaluated at all.

Everything else is byte-identical to the production engine: the same
``_collect_signals`` causal signal generation, the same ``ExecutionSimulator``
fill/stop/TP1/trail mechanics, the same margin accounting, the same
per-leg ``risk.strategy_risk_scale`` multiplier.

The only drop reason that can still occur is BLOCKED_SIZING: a signal whose
risk-based size rounds to zero (e.g. free margin exhausted, or an entry gap
already past the stop). That is a real economic constraint, not a policy
knob, and is reported separately.

CAVEAT — this is a diagnostic on raw signal-level edge, not a deployable
book: real capital cannot hold an unbounded number of concurrent leveraged
positions in one instrument. Treat the output as "how good is the signal
universe on its own", not as a certifiable equity curve.

Usage:
    python scripts/backtest_zero_drop.py --config config/portfolio-v2-hybrid-live.yaml \
        --start 2020-06-16 --end 2026-06-15
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from breakq.application.backtest.engine import Backtester, _SymbolData
from breakq.application.backtest.metrics import compute_metrics
from breakq.domain.execution import ExecutionSimulator, Portfolio
from breakq.domain.signals import enrich, rs_rank
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.ledger.writer import NullLedgerWriter
from breakq.interface.cli import _apply_overrides, _fetch_universe, build_strategies, make_fundamentals
from breakq.shared.config import set_path
from breakq.shared.timeframes import bars_per_year, tf_seconds

logging.basicConfig(level=logging.WARNING)


def _slice_by_date(frames: dict, cfg) -> dict:
    """Mirrors Backtester.run()'s date-range slice so results are comparable."""
    import pandas as pd

    start_ts = pd.Timestamp(cfg.backtest.start_date, tz="UTC") if cfg.backtest.start_date else None
    end_ts = (pd.Timestamp(cfg.backtest.end_date, tz="UTC") + pd.Timedelta(days=1)) if cfg.backtest.end_date else None
    if start_ts is None and end_ts is None:
        return frames
    sliced = {}
    for sym, fdf in frames.items():
        idx = fdf.index
        mask = pd.Series(True, index=idx)
        if start_ts is not None:
            mask &= idx >= start_ts
        if end_ts is not None:
            mask &= idx < end_ts
        fdf_sliced = fdf.loc[mask]
        if len(fdf_sliced) <= cfg.backtest.warmup_bars + 10:
            continue
        sliced[sym] = fdf_sliced
    return sliced


def run_zero_drop(cfg, args) -> None:
    strategies = build_strategies(cfg)
    data, provider = _fetch_universe(cfg, args)
    if not data:
        print("no data available for any symbol", file=sys.stderr)
        sys.exit(1)

    frames = {sym: enrich(df) for sym, df in data.items()}
    frames = _slice_by_date(frames, cfg)
    if not frames:
        print("no symbols have sufficient data in the requested date range", file=sys.stderr)
        sys.exit(1)

    bt = Backtester(strategies, cfg, calendar=provider.calendar,
                     ledger=NullLedgerWriter(), fundamentals=make_fundamentals(cfg))
    ranks = rs_rank(frames)
    events, n_signals = bt._collect_signals(frames, ranks, cfg.scan.timeframe)

    sim = ExecutionSimulator(cfg.execution, cfg.risk)
    sd = {sym: _SymbolData(fdf) for sym, fdf in frames.items()}
    timeline = sorted(set().union(*(set(d.index) for d in sd.values())))
    portfolio = Portfolio(cfg.backtest.initial_equity, tf_seconds(cfg.scan.timeframe),
                          futures=cfg.execution.futures)

    pending: dict[str, object] = {}          # slot_key -> Signal
    pending_by_real: dict[str, list] = {}    # real_symbol -> [slot_key, ...]
    open_by_real: dict[str, list] = {}       # real_symbol -> [slot_key, ...]
    slot_real: dict[str, str] = {}           # slot_key -> real_symbol
    slot_counter: dict[str, int] = {}        # real_symbol -> next slot index
    last_price: dict[str, float] = {}
    eq_vals: list[float] = []
    dropped_sizing = 0

    def alloc_slot(real_sym: str) -> str:
        n = slot_counter.get(real_sym, 0)
        slot_counter[real_sym] = n + 1
        slot = f"{real_sym}#{n}"
        slot_real[slot] = real_sym
        return slot

    for ts in timeline:
        for sym, d in sd.items():
            i = d.pos.get(ts)
            if i is None:
                continue
            bar = d.bar(i)

            for slot in list(pending_by_real.get(sym, [])):
                sig = pending.pop(slot)
                pending_by_real[sym].remove(slot)
                equity_now = portfolio.equity(last_price)
                throttle = float(cfg.risk.strategy_risk_scale.get(sig.strategy, 1.0))
                pos = sim.open_from_signal(portfolio, sig, bar.open, ts, equity_now, bar, throttle)
                if pos is None:
                    dropped_sizing += 1
                    continue
                open_by_real.setdefault(sym, []).append(slot)

            for slot in list(open_by_real.get(sym, [])):
                pos = portfolio.positions.get(slot)
                if pos is None:
                    open_by_real[sym].remove(slot)
                    continue
                sim.manage_bar(portfolio, pos, bar)
                if slot in portfolio.positions:
                    last_price[slot] = bar.close
                else:
                    open_by_real[sym].remove(slot)

        eq_vals.append(portfolio.equity(last_price))

        for sig in events.get(ts, []):
            slot = alloc_slot(sig.symbol)
            pending[slot] = dataclasses.replace(sig, symbol=slot)
            pending_by_real.setdefault(sig.symbol, []).append(slot)

    if timeline:
        last_ts = timeline[-1]
        for slot, pos in list(portfolio.positions.items()):
            real_sym = slot_real[slot]
            d = sd.get(real_sym)
            cur_bar = d.bar(d.pos[last_ts]) if (d is not None and last_ts in d.pos) else None
            ref = last_price.get(slot, pos.entry_price)
            sim.close_full(portfolio, pos, ref, cur_bar, last_ts, "end_of_data")
        eq_vals[-1] = portfolio.equity(last_price)

    import pandas as pd
    equity = pd.Series(eq_vals, index=pd.DatetimeIndex(timeline), name="equity")
    metrics = compute_metrics(equity, portfolio.trades, bars_per_year(cfg.scan.timeframe, bt.calendar))

    filled = len(portfolio.trades)
    print(f"\n=== ZERO-DROP EXPERIMENT: {args.config} ===")
    print(f"signals qualified: {n_signals}")
    print(f"trades opened:      {filled}")
    print(f"dropped (sizing):   {dropped_sizing}  <- the only remaining drop reason")
    print(f"(BLOCKED_DUPLICATE / BLOCKED_LIMIT / BLOCKED_HEAT / BLOCKED_BRAKE: all bypassed)\n")
    for k in ("initial_equity", "final_equity", "total_return", "cagr", "sharpe", "sortino",
              "max_drawdown", "trades", "win_rate", "profit_factor", "avg_r"):
        if k in metrics:
            print(f"{k:>16}: {metrics[k]}")

    by_strat: dict = {}
    for t in portfolio.trades:
        by_strat.setdefault(t.strategy, []).append(t)
    if by_strat:
        print("\nper-strategy:")
        for name, ts_ in sorted(by_strat.items()):
            wins = sum(1 for t in ts_ if t.pnl > 0)
            net = sum(t.pnl for t in ts_)
            print(f"  {name:<14} trades={len(ts_):<5} win_rate={wins/len(ts_):.3f} net_pnl={net:,.2f}")

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["symbol", "strategy", "direction", "entry_ts", "exit_ts",
                        "entry_price", "exit_price", "qty", "pnl", "r_multiple", "reason"])
            for t in portfolio.trades:
                w.writerow([t.symbol.split("#")[0], t.strategy, t.direction, t.entry_ts, t.exit_ts,
                            t.entry_price, t.exit_price, t.qty, round(t.pnl, 2),
                            round(t.r_multiple, 4), t.reason])
        print(f"\ntrades written to {out_path}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", required=True)
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    ap.add_argument("--out", help="optional path to write a trades CSV")
    args = ap.parse_args()
    args.provider = None
    args.symbols = None
    args.timeframe = None
    args.equity = None
    args.bars = None
    args.min_score = None
    args.no_fundamentals = False

    cfg = load_config(args.config)
    _apply_overrides(cfg, args)
    for kv in args.set:
        key, _, val = kv.partition("=")
        set_path(cfg, key, val)

    run_zero_drop(cfg, args)


if __name__ == "__main__":
    main()
