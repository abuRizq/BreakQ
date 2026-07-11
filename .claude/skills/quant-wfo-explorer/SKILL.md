---
name: quant-wfo-explorer
description: Grid SEARCH engine for BreakQ parameter spaces with search-level overfit statistics (PBO, Reality Check, SPA, FDR). Use when asked to search/sweep/scan a strategy parameter grid, find the best parameters by out-of-sample performance, or check whether a parameter search found a real edge vs noise-mining. The training/search stage of the closed-loop parameter optimizer (feed its winner to quant-micro-validator).
---

# Quant WFO Explorer — the parameter search engine

This is the **search / training** stage of the closed-loop optimizer. It runs
BreakQ's **grid-mode validation** (`breakq validate --grid`) over a parameter
grid **in one process**: every candidate is evaluated over one shared purged
block partition (one data fetch, one indicator pass, parallel backtests), then
the *whole population* is judged with the canonical data-snooping statistics:

- **CSCV-PBO** — probability the in-sample winner is an overfitting artifact
  (< 0.2 healthy, > 0.5 = the search is noise-mining);
- **White's Reality Check** and **Hansen's SPA** — does the best candidate beat
  zero *after accounting for how many candidates were tried* (p < 0.05 = real);
- **BH-FDR** — how many candidates survive false-discovery control;
- candidates ranked by the **lower bound of a stationary-bootstrap CI** on
  OOS Sharpe (never the selection-inflated point estimate).

**All paths are relative to the repo root (`D:\projects\BreakQ`). Run from there.**

## Pipeline position

```
quant-wfo-explorer  ->  quant-micro-validator  ->  quant-robustness-judge
   (SEARCH grid)         (FAST filter+feedback)      (FINAL certification)
```

## Run

```bash
# Search a 3x2 grid on the production config (real cached data)
python .claude/skills/quant-wfo-explorer/driver.py \
    --config config/backtest-fundamentals.yaml \
    --grid strategies.breakout.lookback=20,30,40 \
    --grid risk.stop_atr_mult=1.5,2.0

# Offline smoke test (synthetic, no network)
python .claude/skills/quant-wfo-explorer/driver.py \
    --grid strategies.breakout.vol_z_min=0.8,1.5 --bars 3000
```

- `--grid PARAM=v1,v2,...` (repeatable) — axes are cartesian-multiplied.
- `--config CFG`, `--bars N`, `--top N`.
- `--level quick|standard|deep` (default quick; deep adds Romano-Wolf StepM).
- Unrecognized flags forward to `breakq validate`.

It shells out to `breakq validate --json --grid ...` (schema `breakq.agent/2`).

## Output (stdout JSON)

```jsonc
{
  "schema": "quant-wfo-explorer/2",
  "grid": ["strategies.breakout.lookback=20,30,40", ...],
  "n_cells": 6,
  "search_verdict": "APPROVED",        // the SELECTION process verdict
  "search": {
    "pbo": 0.12,                       // probability of backtest overfitting
    "rc_pvalue": 0.03,                 // White's Reality Check
    "spa_pvalue": 0.02,                // Hansen's SPA
    "fdr_survivors": 2,                // candidates surviving BH-FDR
    "stepm_significant": null          // deep level: exactly which are real
  },
  "ranked": [
    {"rank": 1, "params": {"strategies.breakout.lookback": "30", ...},
     "sharpe_ann": 1.42, "oos_sharpe_ci": [0.61, 2.20],
     "total_return": 0.83, "n_trades": 214,
     "p_value": 0.011, "fdr_significant": true, "stepm_significant": null},
    ...
  ],
  "best": { ...ranked[0]... },
  "workspace": "runs/<id>"
}
```

## How to read it

1. **`search.pbo` and `search.spa_pvalue` come first.** If PBO > 0.5 or SPA
   p > 0.10, the search itself found nothing — do not promote ANY cell; widen
   the data or rethink the axis, don't cherry-pick the best row.
2. `ranked[0]` (the CI-lower-bound winner) is the candidate to feed to
   **quant-micro-validator**; prefer cells with `fdr_significant: true`.
3. Keep grids coarse: the grid size feeds the DSR trial count of every later
   validation, so every cell you add makes the final certification harder —
   exactly as it should.
