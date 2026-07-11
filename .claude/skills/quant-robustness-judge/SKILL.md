---
name: quant-robustness-judge
description: Final certification gate for a tuned BreakQ strategy — submits it to the full Validation Stack v2 (all eight suites at deep level, including canonical CPCV, ~1000 Monte-Carlo permutation tests, random-entry nulls, Sobol plateaus, friction/capacity/data stress and kill-switches) and returns the folded verdict as JSON with tearsheet/report paths. Use when asked to certify/judge/sign-off/finalize a strategy or parameter set, run the full validation suite, get the deployment verdict, or produce the final tearsheet. The certification stage of the closed-loop optimizer (run ONLY on the best survivor of quant-micro-validator).
---

# Quant Robustness Judge — the final certification gate

This is the **certification** stage of the closed-loop optimizer. It submits a
fully-tuned candidate to the complete **Validation Stack v2** at the deep
level — every suite, full sampling budgets:

| suite | question |
|---|---|
| significance | distinguishable from noise? (HAC PSR/DSR, minTRL, ledger-wired trial counts) |
| temporal | generalizes forward? (purged walk-forward, paired stats, regimes) |
| overfit | selection bias / path luck? (canonical CPCV, ~1000 permutations, random-entry nulls) |
| parameter | plateau or needle? (Sobol box, response surfaces) |
| asset | one lucky market? (leave-k-out, HHI) |
| execution | survives 2-3x frictions + capacity? |
| data | survives noisy/gappy data? |
| fitness | holistically healthy? (kill-switches → VETOED) |

**All paths are relative to the repo root (`D:\projects\BreakQ`). Run from there.**
Deep level runs on the order of a thousand backtests (kernel-parallel) —
expect minutes. Run it only on the best surviving candidate.

## Run

```bash
python .claude/skills/quant-robustness-judge/driver.py \
    --config config/backtest-fundamentals.yaml \
    --set strategies.breakout.lookback=30

# Faster preliminary pass
python .claude/skills/quant-robustness-judge/driver.py \
    --config config/candidate.yaml --level standard
```

It shells out to `breakq validate --json --level deep` (schema `breakq.agent/2`).

## Output (stdout JSON)

```jsonc
{
  "schema": "quant-robustness-judge/2",
  "verdict": "APPROVED",   // CERTIFIED | APPROVED | PROVISIONAL | REJECTED |
                           // VETOED | INCONCLUSIVE | ERROR
  "certified": false,
  "deployable": true,      // CERTIFIED or APPROVED
  "score": 71.4,
  "suites": {"significance": {"verdict": "PASS", "score": 83.0}, ...},
  "kill_switches": [],
  "failures": [],
  "suggestions": [...],
  "n_trials": {"declared": 0, "ledger": 37, "grid": null, "effective": 37},
  "machine_report": "runs/<id>/machine/validation.json",
  "tearsheet": "runs/<id>/human/tearsheet.html",
  "report": "runs/<id>/human/validation_report.md",
  "workspace": "runs/<id>"
}
```

## Interpreting the verdict

- **CERTIFIED** — score ≥ 80, zero FAILs, zero kill-switches, zero WARNs in the
  critical suites. Deployable, exit 0.
- **APPROVED** — score ≥ 65, zero FAILs/kills. Deployable, exit 0.
- **PROVISIONAL** — WARNs present. Deployable only with explicit human
  sign-off (demo-soak first). Exit 2.
- **REJECTED / VETOED** — a gate failed / a kill-switch tripped. Exit 1.
- **INCONCLUSIVE** — a critical suite couldn't gather enough evidence
  (trades/folds); widen history before concluding anything. Exit 3.

The `tearsheet` is a self-contained HTML with the REAL distributions
(CPCV paths, permutation nulls, parameter surfaces) for the human committee.
