#!/usr/bin/env python
"""Driver for the quant-wfo-explorer skill — the parameter SEARCH engine.

Runs a Walk-Forward Optimization (BreakQ's ``wfocv`` protocol) over a parameter
GRID and returns the In-Sample / Out-of-Sample metrics for each candidate as one
JSON blob, ranked best-OOS-first.  This is the "training / search" stage of the
closed-loop optimizer: it tells the agent *which region of the parameter space
holds an out-of-sample edge* before any candidate is spent on the heavier QSIM /
MOFP / full-robustness gates.

Each grid cell is evaluated by the *production* pipeline via:

    python -m breakq wfocv --json --quick --set p=v --set q=w ...

so the IS/OOS numbers come straight from the overlapping walk-forward engine
(24m→6m train→OOS folds) — no re-implemented split logic, no lookahead.

Usage (run from the repo root, D:\\projects\\BreakQ):

    # Search a 3x2 grid on the production config (real cached data)
    python .claude/skills/quant-wfo-explorer/driver.py \
        --config config/backtest-fundamentals.yaml \
        --grid strategies.breakout.lookback=20,30,40 \
        --grid risk.stop_atr_mult=1.5,2.0

    # Offline smoke test (synthetic, no network) — small grid
    python .claude/skills/quant-wfo-explorer/driver.py \
        --grid strategies.breakout.vol_z_min=0.8,1.5 --bars 3000

Grids are cartesian-multiplied, so keep them coarse (each cell runs many
backtests).  ``--quick`` is ON by default; pass ``--full`` for the full budget.
Anything after a bare ``--`` (or any unrecognized flag) is forwarded verbatim to
``breakq wfocv``.
"""
from __future__ import annotations

import argparse
import itertools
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


def run_wfocv(overrides: dict, base_args: list[str], quick: bool) -> dict:
    """Run one wfocv cell and return the parsed --json envelope (or an error dict)."""
    cmd = [sys.executable, "-m", "breakq", "wfocv", "--json"]
    if quick:
        cmd.append("--quick")
    for key, val in overrides.items():
        cmd += ["--set", f"{key}={val}"]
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


def wf_metrics(env: dict) -> dict:
    """Pull the walk-forward IS/OOS aggregate out of a wfocv envelope."""
    fb = env.get("feedback") or {}
    wf = next((e for e in fb.get("engines", []) if e.get("key") == "walkforward"), {})
    m = wf.get("metrics") or {}
    return {
        "wf_verdict": wf.get("verdict"),
        "mean_is": m.get("mean_is"),
        "mean_oos": m.get("mean_oos"),
        "wfe": m.get("wfe"),
        "oos_positive_fraction": m.get("oos_positive_fraction"),
        "mean_oos_expectancy": m.get("mean_oos_expectancy"),
        "usable_folds": m.get("usable_folds"),
        "wf_reasons": wf.get("reasons", []),
    }


def _rank_key(cell: dict):
    """Best first: higher OOS metric, then WFE, then robustness index.

    Cells that errored or produced no usable OOS folds sink to the bottom.
    """
    valid = cell.get("verdict") not in (None, "ERROR", "INCONCLUSIVE") \
        and cell.get("mean_oos") is not None
    oos = cell.get("mean_oos")
    wfe = cell.get("wfe")
    idx = cell.get("robustness_index")
    return (
        1 if valid else 0,
        oos if oos is not None else -1e9,
        wfe if wfe is not None else -1e9,
        idx if idx is not None else -1e9,
    )


def main() -> int:
    p = argparse.ArgumentParser(
        prog="quant-wfo-explorer",
        description="Walk-forward grid search; returns ranked IS/OOS metrics as JSON.")
    p.add_argument("--grid", action="append", default=[], metavar="PARAM=v1,v2,...",
                   help="a parameter axis to sweep (repeatable, cartesian-multiplied)")
    p.add_argument("--config", help="base YAML config (default: offline synthetic)")
    p.add_argument("--bars", type=int, help="history length in bars")
    p.add_argument("--full", action="store_true",
                   help="use the full wfocv budget (default is --quick)")
    p.add_argument("--top", type=int, default=0,
                   help="only emit the top-N ranked cells (0 = all)")
    args, extra = p.parse_known_args()

    if not args.grid:
        print(json.dumps({"schema": "quant-wfo-explorer/1", "error":
                          "no --grid axes given; nothing to search"}, indent=2))
        return 2

    # Parse the grid axes into (param, [values]).
    axes: list[tuple[str, list[str]]] = []
    for g in args.grid:
        if "=" not in g:
            print(json.dumps({"error": f"bad --grid {g!r}; expected PARAM=v1,v2"}))
            return 2
        key, _, vals = g.partition("=")
        axes.append((key.strip(), [v.strip() for v in vals.split(",") if v.strip()]))

    # Base breakq args: offline synthetic unless a config is given.
    base_args = list(extra)
    if args.config:
        base_args += ["--config", args.config]
    elif "--provider" not in extra:
        base_args += ["--provider", "synthetic", "--symbols", "ALPHA,BETA"]
    if args.bars is not None:
        base_args += ["--bars", str(args.bars)]

    keys = [k for k, _ in axes]
    combos = list(itertools.product(*[vals for _, vals in axes]))
    print(f"[wfo-explorer] searching {len(combos)} cell(s) across {keys} "
          f"({'quick' if not args.full else 'full'} budget)...", file=sys.stderr)

    cells: list[dict] = []
    for i, values in enumerate(combos, 1):
        overrides = dict(zip(keys, values))
        print(f"[wfo-explorer] cell {i}/{len(combos)}: {overrides}", file=sys.stderr, flush=True)
        env = run_wfocv(overrides, base_args, quick=not args.full)
        fb = env.get("feedback") or {}
        cell = {
            "params": overrides,
            "verdict": env.get("verdict"),
            "passed": env.get("passed"),
            "robustness_index": fb.get("robustness_index"),
            "workspace": env.get("workspace"),
            **wf_metrics(env),
        }
        if env.get("verdict") == "ERROR":
            cell["error"] = env.get("error")
        cells.append(cell)

    cells.sort(key=_rank_key, reverse=True)
    if args.top and args.top > 0:
        ranked = cells[:args.top]
    else:
        ranked = cells

    best = ranked[0] if ranked and _rank_key(ranked[0])[0] == 1 else None
    result = {
        "schema": "quant-wfo-explorer/1",
        "grid": {k: v for k, v in axes},
        "n_cells": len(cells),
        "ranked": ranked,
        "best": best,
        "note": ("Ranked best-OOS-first. 'mean_oos' is the out-of-sample edge "
                 "(higher = better), 'wfe' the walk-forward efficiency "
                 "(OOS/IS; >=0.5 is healthy). Feed 'best.params' to "
                 "quant-micro-validator next."),
    }
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
