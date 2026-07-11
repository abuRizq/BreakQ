#!/usr/bin/env python
"""Driver for the quant-wfo-explorer skill — the parameter SEARCH engine.

Runs BreakQ's grid-mode validation (``breakq validate --grid``) over a
parameter grid IN ONE PROCESS: every candidate is evaluated over one shared
purged block partition (one data fetch, one indicator pass, kernel-parallel
backtests), then the whole population is judged with the canonical
data-snooping statistics — CSCV-PBO, White's Reality Check, Hansen's SPA and
BH-FDR — and ranked by the LOWER BOUND of a stationary-bootstrap CI on
out-of-sample Sharpe (never the selection-bias-inflated point estimate).

Usage (run from the repo root, D:\\projects\\BreakQ):

    # Search a 3x2 grid on the production config (real cached data)
    python .claude/skills/quant-wfo-explorer/driver.py \
        --config config/backtest-fundamentals.yaml \
        --grid strategies.breakout.lookback=20,30,40 \
        --grid risk.stop_atr_mult=1.5,2.0

    # Offline smoke test (synthetic, no network) — small grid
    python .claude/skills/quant-wfo-explorer/driver.py \
        --grid strategies.breakout.vol_z_min=0.8,1.5 --bars 3000

Grids are cartesian-multiplied.  ``--level quick`` is the default; use
``--level standard|deep`` for more blocks/bootstrap (deep adds Romano-Wolf
StepM identification).  Anything unrecognized is forwarded to
``breakq validate``.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows console
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[3]   # repo root (…/BreakQ)


def run_grid(grid_axes: list[str], base_args: list[str], level: str) -> dict:
    cmd = [sys.executable, "-m", "breakq", "validate", "--json",
           "--level", level]
    for axis in grid_axes:
        cmd += ["--grid", axis]
    cmd += base_args
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    out = (proc.stdout or "").strip()
    if not out:
        return {"verdict": "ERROR", "passed": False,
                "error": f"no JSON on stdout (exit {proc.returncode}); "
                         f"stderr tail: {(proc.stderr or '')[-400:]}"}
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        return {"verdict": "ERROR", "passed": False,
                "error": f"unparseable stdout ({exc}); head: {out[:200]}"}


def main() -> int:
    p = argparse.ArgumentParser(
        prog="quant-wfo-explorer",
        description="Grid search with search-level overfit statistics; "
                    "returns ranked candidates as JSON.")
    p.add_argument("--grid", action="append", default=[], metavar="PARAM=v1,v2,...",
                   help="a parameter axis to sweep (repeatable, cartesian-multiplied)")
    p.add_argument("--config", help="base YAML config (default: offline synthetic)")
    p.add_argument("--bars", type=int, help="history length in bars")
    p.add_argument("--level", choices=["quick", "standard", "deep"],
                   default="quick", help="validation effort level (default quick)")
    p.add_argument("--top", type=int, default=0,
                   help="only emit the top-N ranked candidates (0 = all)")
    args, extra = p.parse_known_args()

    if not args.grid:
        print(json.dumps({"schema": "quant-wfo-explorer/2", "error":
                          "no --grid axes given; nothing to search"}, indent=2))
        return 2

    base_args = list(extra)
    if args.config:
        base_args += ["--config", args.config]
    elif "--provider" not in extra:
        base_args += ["--provider", "synthetic", "--symbols", "ALPHA,BETA"]
    if args.bars is not None:
        base_args += ["--bars", str(args.bars)]

    print(f"[wfo-explorer] one-process grid search across {args.grid} "
          f"({args.level} level)...", file=sys.stderr, flush=True)
    env = run_grid(args.grid, base_args, args.level)

    if env.get("verdict") == "ERROR":
        print(json.dumps({"schema": "quant-wfo-explorer/2",
                          "verdict": "ERROR",
                          "error": env.get("error")}, indent=2))
        return 2

    candidates = env.get("candidates") or []
    ranked = candidates[: args.top] if args.top and args.top > 0 else candidates
    search = env.get("search") or {}
    result = {
        "schema": "quant-wfo-explorer/2",
        "grid": args.grid,
        "n_cells": search.get("n_candidates", len(candidates)),
        "search_verdict": env.get("verdict"),
        "search": {
            "pbo": search.get("pbo"),
            "rc_pvalue": search.get("rc_pvalue"),
            "spa_pvalue": search.get("spa_pvalue"),
            "fdr_survivors": search.get("fdr_survivors"),
            "stepm_significant": search.get("stepm_significant"),
        },
        "ranked": ranked,
        "best": env.get("best"),
        "workspace": env.get("workspace"),
        "note": ("Ranked by the LOWER bound of the OOS-Sharpe bootstrap CI. "
                 "'search.pbo' is the probability the selection itself is "
                 "overfit (<0.2 healthy); 'rc/spa_pvalue' test whether the "
                 "best candidate beats zero AFTER the search breadth "
                 "(<0.05 = real). Feed 'best.params' to "
                 "quant-micro-validator next."),
    }
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
