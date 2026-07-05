"""Validate the WFO-CV protocol end-to-end on REAL historical data.

A temporal-isolation firewall is only trustworthy if it *discriminates*: it must
both CERTIFY a robust strategy as deployable AND CONDEMN a known over-fit / path-
dependent one.  A firewall that is only ever checked to say PASS proves nothing.
This script runs the full Hybrid Cross-Validation protocol on real, cached
Binance history (never synthetic prices — per the authentic-data mandate; CPCV's
synthetic *paths* are recombinations of those real blocks) on the production
config and expects INSTITUTIONAL_GRADE / ROBUST / DEPLOYABLE.

The script exits 0 if the production combo is deployable, 1 otherwise.

Run:  python scripts/validate_wfocv.py [--quick] [--bars N]
"""
from __future__ import annotations

import argparse
import logging
import sys

from rich.console import Console

from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import BinanceProvider, CachedProvider
from breakq.application.wfocv import WFOCVHarness, WFOCVProtocol, render_console

logging.basicConfig(level=logging.WARNING)
console = Console()

PROD_CONFIG = "config/backtest-fundamentals.yaml"


def load_data(cfg, bars: int):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    data = {}
    for sym in cfg.scan.symbols:
        df = provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=bars)
        if len(df) > cfg.backtest.warmup_bars + 50:
            data[sym] = df
    return data


def _apply_quick(cfg):
    # Mirror the CLI --quick budget: shrink ONLY the CPCV path family, never
    # purged_cv.n_folds (that would perturb the PSR/DSR statistical verdict).
    cfg.wfocv.cpcv.n_groups = min(cfg.wfocv.cpcv.n_groups, 8)
    cfg.wfocv.cpcv.target_paths = min(cfg.wfocv.cpcv.target_paths, 300)


def run_protocol(config_path, label, bars, quick):
    console.rule(f"[bold]{label}")
    cfg = load_config(config_path)
    if quick:
        _apply_quick(cfg)
    data = load_data(cfg, bars)
    console.print(f"[dim]loaded {len(data)} symbols x ~{bars} real 4h bars from {config_path}[/dim]")
    if not data:
        console.print(f"[red]no cached data for {config_path}; cannot validate[/red]")
        return None
    harness = WFOCVHarness(cfg, data, calendar="crypto")
    report = WFOCVProtocol(harness, cfg).run(
        progress=lambda s: console.print(f"  [dim]- {s}[/dim]"))
    render_console(report, console)
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="reduced validation budget")
    ap.add_argument("--bars", type=int, default=7000, help="real bars to load per symbol")
    args = ap.parse_args()

    prod = run_protocol(PROD_CONFIG, "production combo (expect deployable)", args.bars, args.quick)

    if prod is None:
        console.print("[red]could not load data for the production config; validation inconclusive[/red]")
        return 2

    prod_ok = prod.deployable

    console.rule("[bold]WFO-CV verdict")
    console.print(
        f"production : {prod.final_verdict:>18}  -> {'PASS' if prod_ok else 'FAIL'} "
        f"(expected deployable)")

    if prod_ok:
        console.print("[green]WFO-CV PASS: production combo certified deployable.[/green]")
        return 0
    console.print("[red]WFO-CV FAIL: production combo did not reach deployable grade.[/red]")
    return 1


if __name__ == "__main__":
    sys.exit(main())
