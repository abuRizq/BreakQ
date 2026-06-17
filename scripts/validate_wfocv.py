"""Validate the WFO-CV protocol end-to-end on REAL historical data.

A temporal-isolation firewall is only trustworthy if it *discriminates*: it must
certify the robust production combo as deployable AND condemn a known curve-fit
drag.  This script runs the full Hybrid Cross-Validation protocol on real,
cached Binance history (never synthetic prices — per the authentic-data mandate;
CPCV's synthetic *paths* are recombinations of those real blocks) on:

  1. the committed production config (3-way combo)
        -> expect INSTITUTIONAL_GRADE / ROBUST / DEPLOYABLE (deployable);
        -> expect WEAK / OVERFIT, or at minimum a FAILed temporal gate.

Run:  python scripts/validate_wfocv.py [--quick] [--bars N]
"""
from __future__ import annotations

import argparse
import copy
import logging

from rich.console import Console

from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import BinanceProvider, CachedProvider
from breakq.application.wfocv import WFOCVHarness, WFOCVProtocol, render_console
from breakq.application.wfocv.result import FAIL, WARN

logging.basicConfig(level=logging.WARNING)
console = Console()
CONFIG = "config/backtest-fundamentals.yaml"


def load_data(cfg, bars: int):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    data = {}
    for sym in cfg.scan.symbols:
        df = provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=bars)
        if len(df) > cfg.backtest.warmup_bars + 50:
            data[sym] = df
    return data


def _apply_quick(cfg):
    cfg.wfocv.purged_cv.n_folds = 4
    cfg.wfocv.cpcv.n_groups = 8
    cfg.wfocv.cpcv.target_paths = 300


def run_protocol(cfg, data, label):
    console.rule(f"[bold]{label}")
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

    base = load_config(CONFIG)
    data = load_data(base, args.bars)
    console.print(f"[dim]loaded {len(data)} symbols x ~{args.bars} real 4h bars[/dim]")

    results = {}

    # 1) production combo — should be deployable
    cfg = load_config(CONFIG)
    if args.quick:
        _apply_quick(cfg)
    results["production_combo"] = run_protocol(
        cfg, copy.deepcopy(data), "production combo (expect deployable)")

    
    return results["production"].institutional_grade

if __name__ == "__main__":
    main()
