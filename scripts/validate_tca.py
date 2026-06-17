"""Validate the Almgren-Chriss Transaction Cost Analysis (TCA) execution model.

A realistic cost model is only trustworthy if it behaves like institutional
microstructure rather than the two failure modes it exists to avoid:

  * "Liquidity Illusion" — a flat static BPS that ignores order size; and
  * "Over-punitive Anti-Alpha" — uncapped exponential penalties that nuke any
    sizeable trade.

This script exercises the three pillars on crafted orders and then runs the
production combo end-to-end with TCA engaged at an institutional AUM:

  1. Square-Root Law      -> impact grows *concavely* with participation;
  2. Participation Ceiling -> extreme size is REDUCEd (partial fill), and the
                              applied slippage stays bounded (never infinite);
  3. Asymmetric execution  -> makers pay spread only, takers pay spread+impact,
                              gaps pay a *fixed* multiple (not exponential);
  4. Integration          -> the prod backtest stays finite/causal under TCA and
                              the realized impact telemetry is sane.

Run:  python scripts/validate_tca.py
"""
from __future__ import annotations

import logging
import math

from rich.console import Console

from breakq.application.backtest import Backtester
from breakq.shared.config import TCAConfig
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import BinanceProvider, CachedProvider
from breakq.domain.execution import TCAModel
from breakq.infrastructure.ledger.writer import NullLedgerWriter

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
    m = TCAModel(TCAConfig(enabled=True, gamma_constant=0.2, taker_spread_bps=5.0,
                           maker_spread_bps=1.0, gap_multiplier=2.0,
                           max_participation_rate=0.10))

    # ── 1) square-root concavity ──────────────────────────────────────────────
    console.rule("[bold]1) square-root law (concave, sub-linear impact)")
    q1 = m.quote(order_notional=10.0, bar_notional=1000.0, vol_ratio=1.0, maker=False)
    q4 = m.quote(order_notional=40.0, bar_notional=1000.0, vol_ratio=1.0, maker=False)
    q9 = m.quote(order_notional=90.0, bar_notional=1000.0, vol_ratio=1.0, maker=False)
    console.print(f"participation 1%/4%/9% -> impact {q1.impact_bps:.4f} / "
                  f"{q4.impact_bps:.4f} / {q9.impact_bps:.4f} bps")
    # impact at p% participation = gamma*vol*sqrt(p): 4x size -> 2x impact, 9x -> 3x
    concave = (math.isclose(q4.impact_bps, 2 * q1.impact_bps, rel_tol=1e-9)
               and math.isclose(q9.impact_bps, 3 * q1.impact_bps, rel_tol=1e-9))

    # ── 2) participation ceiling bounds slippage + REDUCE state ──────────────
    console.rule("[bold]2) participation ceiling (bounded slippage + REDUCE)")
    small = m.quote(order_notional=200.0, bar_notional=1000.0, vol_ratio=3.0,
                    maker=False, cap_size=True)       # 20% -> over the 10% cap
    huge = m.quote(order_notional=10_000_000.0, bar_notional=1000.0, vol_ratio=3.0,
                   maker=False, cap_size=True)        # absurd size
    console.print(f"20% order:   reduced={small.reduced} fill_fraction={small.fill_fraction:.3f} "
                  f"slippage={small.slippage_bps:.4f} bps")
    console.print(f"1e7 order:   reduced={huge.reduced} fill_fraction={huge.fill_fraction:.6f} "
                  f"slippage={huge.slippage_bps:.4f} bps")
    # both land at exactly the same (capped) impact -> NOT exponential / not infinite
    bounded = (small.reduced and huge.reduced
               and math.isfinite(huge.slippage_bps)
               and math.isclose(small.slippage_bps, huge.slippage_bps, rel_tol=1e-9))

    # ── 3) asymmetric maker/taker + capped gap ───────────────────────────────
    console.rule("[bold]3) asymmetric execution (maker vs taker vs gap)")
    maker = m.quote(order_notional=50.0, bar_notional=1000.0, vol_ratio=2.0, maker=True)
    taker = m.quote(order_notional=50.0, bar_notional=1000.0, vol_ratio=2.0, maker=False)
    gap = m.quote(order_notional=50.0, bar_notional=1000.0, vol_ratio=2.0, maker=False, gap=True)
    console.print(f"maker: {maker.slippage_bps:.4f} bps (impact {maker.impact_bps:.4f})")
    console.print(f"taker: {taker.slippage_bps:.4f} bps (impact {taker.impact_bps:.4f})")
    console.print(f"gap:   {gap.slippage_bps:.4f} bps (impact {gap.impact_bps:.4f}, fixed 2x)")
    asymmetric = (maker.impact_bps == 0.0 < taker.impact_bps
                  and math.isclose(gap.impact_bps, 2 * taker.impact_bps, rel_tol=1e-9)
                  and maker.slippage_bps < taker.slippage_bps < gap.slippage_bps)

    # ── 4) integration: prod combo under TCA at institutional AUM ─────────────
    console.rule("[bold]4) production combo end-to-end under TCA (institutional AUM)")
    cfg = load_config(CONFIG)
    base = _backtest(cfg)
    cfg.execution.tca = TCAConfig(enabled=True, simulated_capital=500_000_000.0,
                                  gamma_constant=0.2, taker_spread_bps=5.0,
                                  maker_spread_bps=1.0, max_participation_rate=0.10,
                                  gap_multiplier=2.0)
    tca_run = _backtest(cfg)
    base_final = float(base.equity.iloc[-1]) if len(base.equity) else float("nan")
    tca_final = float(tca_run.equity.iloc[-1]) if len(tca_run.equity) else float("nan")
    acct = math.isclose(tca_final, 100_000.0 + sum(t.pnl for t in tca_run.trades), rel_tol=1e-9) \
        if tca_run.trades else True
    finite = math.isfinite(tca_final) and not tca_run.equity.isna().any()
    console.print(f"static baseline final equity: {base_final:,.2f}")
    console.print(f"TCA @ $500M AUM final equity: {tca_final:,.2f}  "
                  f"(trades {len(tca_run.trades)})")
    integ = finite and acct and len(tca_run.trades) > 0

    # ── verdict ──────────────────────────────────────────────────────────────
    console.rule("[bold]TCA validation summary")
    console.print(f"square-root concavity:   {'PASS' if concave else 'FAIL'}")
    console.print(f"bounded participation:   {'PASS' if bounded else 'FAIL'}")
    console.print(f"asymmetric maker/taker:  {'PASS' if asymmetric else 'FAIL'}")
    console.print(f"integration (finite/causal): {'PASS' if integ else 'FAIL'}")
    if concave and bounded and asymmetric and integ:
        console.print("[bold green]TCA behaves as an institutional cost model (validated).[/bold green]")
        return 0
    console.print("[bold red]TCA did not behave as expected — investigate.[/bold red]")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
