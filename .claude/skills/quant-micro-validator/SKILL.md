---
name: quant-micro-validator
description: Fast QSIM + MOFP validation gate for a BreakQ candidate parameter set, returning a JSON verdict WITH detailed failure reasons and parameter-adjustment suggestions. Use when asked to quickly validate/check/screen a candidate strategy or parameter set, find out WHY a strategy failed (drawdown, win rate, significance, concentration, overfit/WFE, Goodhart trade-off), or get actionable feedback to tune parameters. The filter+feedback stage of the closed-loop optimizer (between quant-wfo-explorer and quant-robustness-judge).
---

# Quant Micro Validator — the fast filter + feedback gate

This is the **filter** stage of the closed-loop optimizer. It runs a *fast*
**QSIM** (anti-overfitting structural immunity) and **MOFP** (holistic health)
check on one candidate parameter set and folds them into a single verdict **with
the specific failure reasons** that explain *why* — plus heuristic
**parameter-adjustment suggestions**. That is what lets the agent close the loop:

> reject → read the exact reason → deduce the parameter move → retry

It is far cheaper than the full Robustness Framework, so run it on every
promising candidate the search surfaces — and only send survivors to the judge.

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
- `--config CFG` — base config (defaults to offline synthetic).
- `--baseline CFG` — enables the MOFP trade-off veto (did the change sacrifice a
  pillar to chase a headline metric?).
- `--bars N`, `--full` (full QSIM budget; default is `--quick`).
- Unrecognized flags (`--symbols`, `--no-cache`, …) forward to both subcommands.

It shells out to `breakq qsim --json --quick` and `breakq fitness --json`.

## Output (stdout JSON)

```jsonc
{
  "schema": "quant-micro-validator/1",
  "verdict": "REJECT",                 // PASS | WARN | REJECT
  "passed": false,                     // false only on REJECT
  "recommended_action": "reject",      // promote | promote_with_caution | reject
  "params": {"strategies.breakout.lookback": "30", ...},
  "qsim": {
    "verdict": "FRAGILE", "score": 0.41, "workspace": "runs/<id>",
    "failures": [ {"engine":"significance","verdict":"FAIL",
                   "reasons":["only 12 trades < 30 floor"], "metrics":{...}} ]
  },
  "mofp": {
    "verdict": "NON_VIABLE", "score": 0.0, "grade": "F",
    "category_scores": {"growth": 12.0, "capital_protection": 40.0, ...},
    "failures": [ {"type":"kill_switch","name":"max_drawdown"},
                  {"type":"reason","text":"KILL-SWITCH [max_drawdown]: 0.46 > 0.40"} ]
  },
  "failures": [ "QSIM/significance FAIL: only 12 trades < 30 floor",
                "MOFP kill-switch: max_drawdown", ... ],
  "suggestions": [ "Drawdown too deep: reduce risk — lower risk.stop_atr_mult, ...",
                   "Too few trades to be significant: loosen entries ..." ]
}
```

## The active feedback loop

1. **`verdict == "REJECT"`** → discard the candidate. Read `failures` and
   `suggestions`, apply the directional move (e.g. *drawdown too deep* → lower
   `risk.stop_atr_mult` / `risk.max_position_pct`), and re-validate.
2. **`verdict == "WARN"`** → borderline; promotable with caution. Usually worth a
   small refinement first (see `suggestions`).
3. **`verdict == "PASS"`** → send the params to **quant-robustness-judge** for the
   final certification. A PASS here is necessary but **not** sufficient — only the
   judge (full CPCV / temporal isolation) certifies for deployment.

`suggestions` is heuristic: it maps failure keywords to a concrete directional
hint. Always cross-check against the actual metric values in `qsim`/`mofp`. Exit
code is `1` on REJECT, `0` on WARN/PASS so it can also gate a shell pipeline.
