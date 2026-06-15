"""Validate the WFO-CV protocol end-to-end on REAL historical data.

A temporal-isolation firewall is only trustworthy if it *discriminates*: it must
certify the robust production combo as deployable AND condemn a known curve-fit
drag.  This script runs the full Hybrid Cross-Validation protocol on real,
cached Binance history (never synthetic prices — per the authentic-data mandate;
CPCV's synthetic *paths* are recombinations of those real blocks) on:

  1. the committed production config (3-way combo)
        -> expect INSTITUTIONAL_GRADE / ROBUST / DEPLOYABLE (deployable);
  2. a known *drag* leg in isolation (raw squeeze, all quality gates stripped)
        -> expect WEAK / OVERFIT, or at minimum a FAILed temporal gate.

Run:  python scripts/validate_wfocv.py [--quick] [--bars N]
"""
from __future__ import annotations

import argparse
import copy
import logging

from rich.console import Console

from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.wfocv import WFOCVHarness, WFOCVProtocol, render_console
from breakq.wfocv.result import FAIL, WARN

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

    # 2) raw squeeze, all gates stripped — a known drag
    cfg = load_config(CONFIG)
    if args.quick:
        _apply_quick(cfg)
    cfg.strategies["breakout"]["enabled"] = False
    cfg.strategies["momentum"]["enabled"] = False
    cfg.strategies["squeeze"]["enabled"] = True
    cfg.risk.min_score_by_strategy = {}
    cfg.strategies["squeeze"].update({
        "mom_atr_min": 0.0, "ci_min": 0.0, "ci_max": 200.0, "er_min": 0.0,
        "min_squeeze_bars": 6, "use_trend_filter": False,
    })
    results["raw_squeeze"] = run_protocol(
        cfg, copy.deepcopy(data), "raw squeeze, no gates (expect WEAK/OVERFIT)")

    console.rule("[bold]WFO-CV discrimination summary")
    for label, rep in results.items():
        verdicts = {e.key: e.verdict for e in rep.engines}
        console.print(f"[bold]{label}[/bold]: {rep.final_verdict} "
                      f"(index {rep.robustness_index:.0f}) | {verdicts}")

    prod_ok = results["production_combo"].deployable
    drag_caught = (not results["raw_squeeze"].deployable) or any(
        e.verdict in (FAIL, WARN) for e in results["raw_squeeze"].engines)
    console.print()
    console.print(f"production deployable:   {'PASS' if prod_ok else 'FAIL'}")
    console.print(f"raw-squeeze caught:      {'PASS' if drag_caught else 'FAIL'}")
    if prod_ok and drag_caught:
        console.print("[bold green]WFO-CV discriminates correctly (firewall validated).[/bold green]")
    else:
        console.print("[bold red]WFO-CV did not discriminate as expected - investigate.[/bold red]")


if __name__ == "__main__":
    main()
