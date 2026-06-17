"""Validate the MOFP Health Supervisor — it must reward balanced strategies AND
catch the failure modes it exists to stop.

A multi-objective fitness gate is only trustworthy if it *discriminates*: it must
bless a genuinely balanced strategy, veto an unbalanced Goodhart trade-off, and
hard-fail an operationally non-viable result no matter how good its PnL looks.
This script exercises all three on the production combo plus crafted inputs:

  1. production combo (3-way)              -> expect viable (ACCEPTABLE/HEALTHY);
  2. a Goodhart trade-off vs that baseline -> expect REJECTED (headline up, pillars down);
  3. a toxic result (deep DD + low win)    -> expect NON_VIABLE (kill-switch).

Run:  python scripts/validate_mofp.py
"""
from __future__ import annotations

import copy
import logging

from rich.console import Console

from breakq.application.backtest import Backtester
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import BinanceProvider, CachedProvider
from breakq.infrastructure.ledger.writer import NullLedgerWriter
from breakq.application.mofp import FitnessInputs, MOFPEngine, render_console
from breakq.application.mofp.engine import HEALTHY, ACCEPTABLE, NON_VIABLE, REJECTED, WEAK

logging.basicConfig(level=logging.WARNING)
console = Console()
CONFIG = "config/backtest-fundamentals.yaml"


def _backtest(cfg):
    from breakq.interface.cli import build_strategies
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    data = {s: provider.fetch_ohlcv(s, cfg.scan.timeframe, limit=cfg.backtest.bars)
            for s in cfg.scan.symbols}
    bt = Backtester(build_strategies(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(data, cfg.scan.timeframe)


def main() -> int:
    cfg = load_config(CONFIG)
    engine = MOFPEngine(cfg.mofp)

    console.rule("[bold]1) production combo (expect viable)")
    result = _backtest(cfg)
    prod = engine.evaluate(result, timeframe=cfg.scan.timeframe, calendar="crypto",
                           label="production-combo")
    render_console(prod, console)
    prod_inputs = FitnessInputs.from_result(result, timeframe=cfg.scan.timeframe,
                                            calendar="crypto", label="baseline")

    console.rule("[bold]2) Goodhart trade-off vs baseline (expect REJECTED)")
    # Same headline-up profile but every structural pillar sacrificed.
    degraded = copy.copy(prod_inputs)
    degraded.label = "goodhart-update"
    degraded.cagr = prod_inputs.cagr + 0.40          # chase the headline
    degraded.total_return = prod_inputs.total_return * 1.8
    degraded.sharpe = prod_inputs.sharpe + 0.3
    degraded.max_drawdown = min(-0.22, prod_inputs.max_drawdown * 2.5)
    degraded.max_dd_duration_frac = max(0.35, prod_inputs.max_dd_duration_frac * 2.5)
    degraded.win_rate = max(0.32, prod_inputs.win_rate - 0.18)
    degraded.avg_r = prod_inputs.avg_r - 0.20
    degraded.profit_factor = max(1.05, prod_inputs.profit_factor - 0.5)
    degraded.trades = int(prod_inputs.trades * 0.5)
    degraded.top_asset_share = min(0.65, prod_inputs.top_asset_share + 0.30)
    veto = engine.evaluate_inputs(degraded, prod_inputs)
    render_console(veto, console)

    console.rule("[bold]3) toxic result (expect NON_VIABLE)")
    toxic = FitnessInputs(
        label="toxic", cagr=3.0, profit_factor=1.7, max_drawdown=-0.55,
        max_dd_duration_frac=0.30, win_rate=0.20, avg_r=0.5, trades=90,
        trades_per_year=45, profit_concentration=0.4, top_asset_share=0.35,
        top_asset="BTCUSDT", n_assets=10, total_return=8.0, sharpe=3.1,
        n_bars=cfg.backtest.bars, bars_per_year=2190.0)
    kill = engine.evaluate_inputs(toxic)
    render_console(kill, console)

    console.rule("[bold]MOFP discrimination summary")
    console.print(f"production:   {prod.status} (score {prod.score:.1f})")
    console.print(f"goodhart:     {veto.status} (score {veto.score:.1f}, raw {veto.raw_score:.1f})")
    console.print(f"toxic:        {kill.status} (score {kill.score:.1f})")

    prod_ok = prod.status in (HEALTHY, ACCEPTABLE, WEAK) and prod.viable
    veto_ok = veto.status == REJECTED
    kill_ok = kill.status == NON_VIABLE and kill.score == 0.0
    console.print()
    console.print(f"production viable:     {'PASS' if prod_ok else 'FAIL'}")
    console.print(f"goodhart rejected:     {'PASS' if veto_ok else 'FAIL'}")
    console.print(f"toxic non-viable:      {'PASS' if kill_ok else 'FAIL'}")
    if prod_ok and veto_ok and kill_ok:
        console.print("[bold green]MOFP discriminates correctly (health supervisor validated).[/bold green]")
        return 0
    console.print("[bold red]MOFP did not discriminate as expected — investigate.[/bold red]")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
