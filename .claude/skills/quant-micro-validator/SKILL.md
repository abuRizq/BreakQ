---
name: quant-micro-validator
description: Fast validation gate for a BreakQ candidate parameter set — runs the cheap half of the Validation Stack v2 (significance with HAC-adjusted PSR/DSR, holistic fitness + kill-switches, purged walk-forward, Sobol parameter plateau) and returns PASS/WARN/REJECT with gate-level failure reasons and TYPED directional parameter suggestions. Use when asked to quickly validate/check/screen a candidate strategy or parameter set, find out WHY a strategy failed, or get actionable feedback to tune parameters. The filter+feedback stage of the closed-loop optimizer (between quant-wfo-explorer and quant-robustness-judge).
---

# Quant Micro Validator — the fast filter + feedback gate

This is the **filter** stage of the closed-loop optimizer. It runs the cheap
half of the **Validation Stack v2** on one candidate —

- `significance`: PSR/DSR on HAC-adjusted standard errors, ledger-wired trial
  counts, serially-robust trade expectancy test, minTRL;
- `fitness`: balanced health score + absolute kill-switches (+ the Goodhart
  trade-off veto when `--baseline` is given);
- `temporal`: purged walk-forward with paired fold statistics + regime gates;
- `parameter`: Sobol plateau analysis over the tuned box —

and folds them into one verdict **with the exact gates that failed and typed
directional suggestions**, so the loop closes:

> reject → read the gate → apply the suggested move → retry

**All paths are relative to the repo root (`D:\projects\BreakQ`). Run from there.**

## Pipeline position

```
quant-wfo-explorer  ->  quant-micro-validator  ->  quant-robustness-judge
   (SEARCH grid)         (FAST filter+feedback)      (FINAL certification)
```

## Run

```bash
# Validate a candidate against the production config (cached market data)
python .claude/skills/quant-micro-validator/driver.py \
    --config config/backtest-fundamentals.yaml \
    --set strategies.breakout.lookback=30 --set risk.stop_atr_mult=1.5

# Add the trade-off veto vs a baseline (Goodhart's-Law check)
python .claude/skills/quant-micro-validator/driver.py \
    --config config/candidate.yaml --baseline config/backtest-fundamentals.yaml

# Offline smoke test (synthetic, no network)
python .claude/skills/quant-micro-validator/driver.py --bars 2000 \
    --set strategies.breakout.vol_z_min=1.5
```

- `--set KEY=VALUE` (repeatable) — the candidate parameter overrides.
- `--config CFG`, `--baseline CFG`, `--bars N`.
- `--level quick|standard|deep` (default quick), `--suites` to change the subset.
- Unrecognized flags forward to `breakq validate`.

It shells out to `breakq validate --json --level quick --suites
significance,fitness,temporal,parameter` (schema `breakq.agent/2`).

## Output (stdout JSON)

```jsonc
{
  "schema": "quant-micro-validator/2",
  "verdict": "REJECT",                 // PASS | WARN | REJECT
  "passed": false,
  "recommended_action": "reject",      // promote | promote_with_caution |
                                       // gather_more_evidence | reject | fix_configuration
  "params": {"strategies.breakout.lookback": "30"},
  "validation": {
    "verdict": "REJECTED",             // the underlying validate verdict
    "score": 41.2,
    "suites": {"significance": {"verdict": "FAIL", "score": 36.0,
                                "metrics": {"dsr": 0.21, "psr_hac": 0.88, ...}},
               "temporal": {...}, "fitness": {...}, "parameter": {...}}
  },
  "failures": ["significance/dsr: dsr 0.21 >= 0.5 not met (FAIL)", ...],
  "warnings": [...],
  "suggestions": [
    {"target": "risk.min_score", "direction": "raise",
     "reason": "significance/dsr",
     "text": "DSR below floor at n_trials=37: the edge does not survive its own search breadth ..."}
  ],
  "workspace": "runs/<id>"
}
```

## The active feedback loop

1. **`verdict == "REJECT"`** → discard the candidate. Each entry in
   `suggestions[]` is machine-actionable: `target` is a dotted config path (or
   a named lever like `history`/`scan.symbols`), `direction` the move, `reason`
   the exact `suite/gate` that produced it. Apply, re-validate.
2. **`verdict == "WARN"`** → borderline (PROVISIONAL) or not judgeable
   (INCONCLUSIVE — usually too few trades/folds: widen `--bars` or loosen
   entries before concluding anything).
3. **`verdict == "PASS"`** → send the params to **quant-robustness-judge**.
   A PASS here is necessary but **not** sufficient — only the judge (full
   CPCV + permutation + null + stress battery) certifies for deployment.

Exit code: `1` on REJECT, `0` otherwise.
