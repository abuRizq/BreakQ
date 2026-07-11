"""Validate the Validation Stack v2 end-to-end on REAL historical data.

A promotion gate is only trustworthy if it *discriminates*: it must be able to
judge the production combo on real, cached Binance history (never synthetic
prices — the authentic-data mandate; CPCV's synthetic *paths* are
recombinations of real blocks, permutation nulls are reshuffles of real bars).
This script runs `run_validation` on the production config and reports the
folded verdict with every suite's gates.

Exit codes mirror the CLI contract: 0 = CERTIFIED/APPROVED, 2 = PROVISIONAL,
1 = REJECTED/VETOED, 3 = INCONCLUSIVE (or no data).

Run:  python scripts/validate_stack.py [--level quick|standard|deep] [--bars N]
      python scripts/validate_stack.py --config config/ftmo-hybrid-live.yaml
"""
from __future__ import annotations

import argparse
import logging
import sys

from rich.console import Console

from breakq.application.validation import run_validation
from breakq.application.validation.report.markdown import render_console
from breakq.application.validation.report.workspace import write_workspace
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import BinanceProvider, CachedProvider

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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=PROD_CONFIG, help="config to validate")
    ap.add_argument("--level", choices=["quick", "standard", "deep"],
                    default="standard", help="validation effort level")
    ap.add_argument("--bars", type=int, default=7000,
                    help="real bars to load per symbol")
    args = ap.parse_args()

    console.rule(f"[bold]Validation Stack v2 — {args.config} ({args.level})")
    cfg = load_config(args.config)
    data = load_data(cfg, args.bars)
    if not data:
        console.print(f"[red]no cached data for {args.config}; "
                      f"cannot validate[/red]")
        return 3
    console.print(f"[dim]loaded {len(data)} symbols x ~{args.bars} real "
                  f"{cfg.scan.timeframe} bars[/dim]")

    report = run_validation(
        cfg, data, cfg.scan.timeframe, calendar="crypto", level=args.level,
        progress=lambda s: console.print(f"  [dim]- {s}[/dim]"))
    render_console(report, console)
    out = write_workspace(report, cfg.paths.runs_dir)
    console.print(f"[dim]workspace -> {out['root']}[/dim]")

    console.rule("[bold]verdict")
    console.print(f"{args.config}: {report.final_verdict} "
                  f"(score {report.score:.1f}, exit {report.exit_code})")
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
