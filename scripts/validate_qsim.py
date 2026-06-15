"""Validate the QSIM firewall — it must PASS the robust production combo AND
FAIL deliberately fragile strategies.

A stress-test matrix is only trustworthy if it discriminates: a tool that blesses
everything (or condemns everything) is useless.  This script runs the full QSIM
matrix on:

  1. the committed production config (3-way combo) -> expect IMMUNE/CONDITIONAL;
  2. a known *drag* leg in isolation (raw squeeze, no quality gates) -> expect
     FRAGILE (the project's own history: PF 1.22 / Sharpe 0.45, too thin);
  3. a single-asset-concentrated universe -> expect the Asset-Bias Shield to bite.

Run:  python scripts/validate_qsim.py [--quick]
"""
from __future__ import annotations

import argparse
import copy
import logging

from rich.console import Console

from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.qsim import QSIMHarness, QSIMMatrix, render_console

logging.basicConfig(level=logging.WARNING)
console = Console()
CONFIG = "config/backtest-fundamentals.yaml"


def load_data(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=cfg.backtest.bars)
            for sym in cfg.scan.symbols}


def _apply_quick(cfg):
    cfg.qsim.perturbation.samples = 8
    cfg.qsim.perturbation.grid_points = 2
    cfg.qsim.walkforward.n_splits = 4
    cfg.qsim.significance.bootstrap = 500


def run_matrix(cfg, data, label):
    console.rule(f"[bold]{label}")
    harness = QSIMHarness(cfg, data, calendar="crypto")
    report = QSIMMatrix(harness, cfg).run(
        progress=lambda s: console.print(f"  [dim]- {s}[/dim]"))
    render_console(report, console)
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="reduced sample budget")
    args = ap.parse_args()

    base = load_config(CONFIG)
    data = load_data(base)

    results = {}

    # 1) production combo — should be robust
    cfg = load_config(CONFIG)
    if args.quick:
        _apply_quick(cfg)
    results["production_combo"] = run_matrix(cfg, copy.deepcopy(data), "production combo (expect IMMUNE/CONDITIONAL)")

    # 2) raw squeeze in isolation — a known drag, too thin
    cfg = load_config(CONFIG)
    if args.quick:
        _apply_quick(cfg)
    cfg.strategies["breakout"]["enabled"] = False
    cfg.strategies["momentum"]["enabled"] = False
    cfg.strategies["squeeze"]["enabled"] = True
    # strip ALL quality gates AND the per-strategy score floor -> raw TTM release
    # at the standard global cutoff (the historical drag).  The prod config now
    # carries a squeeze redesign (er floor, trend filter, min_squeeze_bars=3) and
    # a squeeze score floor of 45; the raw-drag arm must reset every one of those,
    # else it inherits the tuned overlay and no longer represents the fragile leg.
    cfg.risk.min_score_by_strategy = {}
    cfg.strategies["squeeze"].update({
        "mom_atr_min": 0.0, "ci_min": 0.0, "ci_max": 200.0, "er_min": 0.0,
        "min_squeeze_bars": 6, "use_trend_filter": False,
    })
    results["raw_squeeze"] = run_matrix(cfg, copy.deepcopy(data), "raw squeeze, no gates (expect FRAGILE)")

    # 3) concentrated universe — invite the Asset-Bias Shield to bite
    cfg = load_config(CONFIG)
    if args.quick:
        _apply_quick(cfg)
    concentrated = {s: data[s] for s in list(data)[:3]}
    results["concentrated_universe"] = run_matrix(cfg, copy.deepcopy(concentrated),
                                                  "3-asset universe (concentration probe)")

    console.rule("[bold]QSIM discrimination summary")
    for label, rep in results.items():
        verdicts = {e.key: e.verdict for e in rep.engines}
        console.print(f"[bold]{label}[/bold]: {rep.overall} (score {rep.score:.2f}) | {verdicts}")

    prod_ok = results["production_combo"].overall in ("IMMUNE", "CONDITIONAL")
    squeeze_caught = results["raw_squeeze"].fragile or any(
        e.verdict in ("FAIL", "WARN") for e in results["raw_squeeze"].engines)
    console.print()
    console.print(f"production robust:        {'PASS' if prod_ok else 'FAIL'}")
    console.print(f"raw-squeeze caught:      {'PASS' if squeeze_caught else 'FAIL'}")
    if prod_ok and squeeze_caught:
        console.print("[bold green]QSIM discriminates correctly (firewall validated).[/bold green]")
    else:
        console.print("[bold red]QSIM did not discriminate as expected — investigate.[/bold red]")


if __name__ == "__main__":
    main()
