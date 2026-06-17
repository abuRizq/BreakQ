"""Validate the QSIM firewall — it must PASS the robust production combo AND
FAIL deliberately fragile strategies.

A stress-test matrix is only trustworthy if it discriminates: a tool that blesses
everything (or condemns everything) is useless.  This script runs the full QSIM
matrix on:

  1. the committed production config (3-way combo) -> expect IMMUNE/CONDITIONAL;
     FRAGILE (the project's own history: PF 1.22 / Sharpe 0.45, too thin);
  3. a single-asset-concentrated universe -> expect the Asset-Bias Shield to bite.

Run:  python scripts/validate_qsim.py [--quick]
"""
from __future__ import annotations

import argparse
import copy
import logging

from rich.console import Console

from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import BinanceProvider, CachedProvider
from breakq.application.qsim import QSIMHarness, QSIMMatrix, render_console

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

    
    return prod_ok

if __name__ == "__main__":
    main()
