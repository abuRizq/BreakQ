---
name: quant-wfo-explorer
description: Walk-Forward Optimization grid SEARCH engine for BreakQ. Use when asked to search/sweep/scan a strategy parameter grid, find the best parameters by out-of-sample performance, run a walk-forward optimization over a parameter space, or get In-Sample/Out-of-Sample (IS/OOS) metrics per candidate. The training/search stage of the closed-loop parameter optimizer (feed its winner to quant-micro-validator).
---

# Quant WFO Explorer — the parameter search engine

This is the **search / training** stage of the closed-loop optimizer. It runs a
**Walk-Forward Optimization** (BreakQ's `wfocv` protocol — overlapping 24m→6m
train→OOS folds) over a **parameter grid** and returns each candidate's
**In-Sample / Out-of-Sample metrics** as one ranked JSON blob, so you can pick
the region of the parameter space that holds a real out-of-sample edge *before*
spending the heavier QSIM / MOFP / full-robustness gates on it.

Every grid cell is evaluated by the **production pipeline** via
`python -m breakq wfocv --json --quick --set <param>=<value> ...`, so the IS/OOS
numbers come straight from the validated walk-forward engine — no re-implemented
split logic, no lookahead.

**All paths are relative to the repo root (`D:\projects\BreakQ`). Run from there.**

## Pipeline position

```
quant-wfo-explorer  ->  quant-micro-validator  ->  quant-robustness-judge
   (SEARCH grid)         (FAST filter+feedback)      (FINAL certification)
```

## Run

```bash
# Search a 3x2 grid on the validated production config (uses cached market data)
python .claude/skills/quant-wfo-explorer/driver.py \
    --config config/backtest-fundamentals.yaml \
    --grid strategies.breakout.lookback=20,30,40 \
    --grid risk.stop_atr_mult=1.5,2.0

# Offline smoke test (synthetic provider, no network)
python .claude/skills/quant-wfo-explorer/driver.py \
    --grid strategies.breakout.vol_z_min=0.8,1.5 --bars 3000

# Only emit the top 3 cells
python .claude/skills/quant-wfo-explorer/driver.py \
    --config config/backtest-fundamentals.yaml \
    --grid strategies.breakout.adx_min=15,18,22 --top 3
```

- `--grid PARAM=v1,v2,...` (repeatable) — the axes to sweep, **cartesian-multiplied**.
  `PARAM` is a dotted config path: `strategies.breakout.lookback`,
  `risk.stop_atr_mult`, `risk.max_open_positions`, `score_weights.trend`,
  `execution.tca.gamma_constant`, `wfocv.walkforward.train_months`, …
- `--config CFG` — base config (defaults to offline synthetic if omitted).
- `--bars N`, `--full` (full budget; default is `--quick`), `--top N`.
- Unrecognized flags (e.g. `--symbols`, `--start`, `--end`, `--no-cache`) are
  forwarded verbatim to `breakq wfocv`.

## Output (stdout JSON)

```jsonc
{
  "schema": "quant-wfo-explorer/1",
  "grid": { "strategies.breakout.lookback": ["20","30","40"], ... },
  "n_cells": 6,
  "ranked": [            // best OOS first
    {
      "params": {"strategies.breakout.lookback": "30", "risk.stop_atr_mult": "1.5"},
      "verdict": "ROBUST",          // wfocv final verdict for the cell
      "robustness_index": 71.0,
      "wf_verdict": "PASS",
      "mean_is": 1.42, "mean_oos": 0.93,   // IS/OOS metric (Sharpe by default)
      "wfe": 0.65,                          // walk-forward efficiency = OOS/IS
      "oos_positive_fraction": 0.80,
      "mean_oos_expectancy": 0.21,          // mean OOS avg-R
      "usable_folds": 5,
      "workspace": "runs/<id>"
    }
    // ...
  ],
  "best": { ... top cell, or null if none produced usable folds ... }
}
```

## How to read it

- **`mean_oos`** is the headline: the out-of-sample edge. Higher is better.
- **`wfe`** (OOS/IS) measures degradation: `>=0.5` healthy, `<0.3` is overfit decay.
- **`oos_positive_fraction`** — share of OOS folds that were net-positive.
- A cell with `verdict: "ERROR"` failed to run (see its `error`); one with
  `usable_folds: 0` had too little history per fold (raise `--bars`).

Take **`best.params`** and hand it to **quant-micro-validator** for the fast
QSIM+MOFP gate. Do **not** treat a high WFO rank as certification — it only says
the edge survives walk-forward; immunity and holistic health are separate gates.

## Cost & gotchas

- Each cell runs *many* backtests (folds + CPCV). Keep grids **coarse**
  (≤ ~9 cells) and rely on the default `--quick` budget while searching.
- `wfocv` auto-fetches enough history to honor the 24/6/6-month windows; on the
  synthetic provider it generates them, so the offline smoke test just works.
- The driver never aborts on a single bad cell — it records the error and keeps
  going, so one pathological parameter set can't sink the whole sweep.
