---
name: quant-robustness-judge
description: Final certification gate for a tuned BreakQ strategy — submits it to the full Robustness Framework (QSIM + MOFP + WFO-CV / CPCV) and returns the folded verdict as JSON with the certification tearsheet path. Use when asked to certify/judge/sign-off/finalize a strategy or parameter set, run the full robustness suite, get the deployment verdict, or produce the final tearsheet. The certification stage of the closed-loop optimizer (run ONLY on the best survivor of quant-micro-validator).
---

# Quant Robustness Judge — the final certification gate

This is the **certification** stage of the closed-loop optimizer. It submits a
fully-tuned candidate to the **complete Robustness Framework** — QSIM (structural
immunity), MOFP (holistic health) and WFO-CV (temporal isolation, including
combinatorial purged CV / path simulation) — and folds the three into one
deterministic verdict, returning the path to the written certification artifacts.

It is the **most expensive** gate, so run it **only on the best surviving
candidate** — the one that already cleared `quant-micro-validator`. Never run it
on every trial.

**All paths are relative to the repo root (`D:\projects\BreakQ`). Run from there.**

## Pipeline position

```
quant-wfo-explorer  ->  quant-micro-validator  ->  quant-robustness-judge
   (SEARCH grid)         (FAST filter+feedback)      (FINAL certification)
```

## Run

```bash
# Certify the best surviving candidate on the production config (cached data)
python .claude/skills/quant-robustness-judge/driver.py \
    --config config/backtest-fundamentals.yaml \
    --set strategies.breakout.lookback=30 --set risk.stop_atr_mult=1.5

# Reduced-budget pass while iterating (drop --quick for the real certification)
python .claude/skills/quant-robustness-judge/driver.py \
    --config config/candidate.yaml --quick

# Offline smoke test (synthetic, no network)
python .claude/skills/quant-robustness-judge/driver.py --bars 3000 --quick
```

- `--set KEY=VALUE` (repeatable) — the final tuned parameters.
- `--config CFG` — base config (defaults to offline synthetic).
- `--bars N`, `--quick` (reduced budget — *not* for the final run),
  `--protocols qsim,mofp,wfocv` (subset).
- Unrecognized flags forward to `breakq robustness`.

It shells out to `breakq robustness --json`.

## Output (stdout JSON)

```jsonc
{
  "schema": "quant-robustness-judge/1",
  "verdict": "CERTIFIED",        // CERTIFIED | ROBUST | CONDITIONAL | FRAGILE | NON_VIABLE | INCONCLUSIVE
  "certified": true,
  "deployable": true,            // true for CERTIFIED / ROBUST / CONDITIONAL
  "robustness_index": 86.0,
  "gates": [
    {"key":"qsim","protocol":"QSIM — Structural Immunity","native_verdict":"IMMUNE",
     "gate":"PASS","score":87.0,"headline":"41 trades, immunity 0.87 across 4 engines"},
    {"key":"mofp","native_verdict":"HEALTHY","gate":"PASS","score":78.0, ...},
    {"key":"wfocv","native_verdict":"INSTITUTIONAL_GRADE","gate":"PASS","score":91.0, ...}
  ],
  "reasons": [ "every gate PASSed at an exceptional composite index (86 >= 80).", ... ],
  "params": {"strategies.breakout.lookback": "30", ...},
  "workspace": "runs/<id>",
  "tearsheet": "runs/<id>/machine/robustness.json",   // full folded certification
  "report":    "runs/<id>/human/robustness_report.md" // narrative committee memo
}
```

## How to read it

- **`CERTIFIED`** — every gate PASSed at an exceptional composite index. Deploy
  with conviction.
- **`ROBUST` / `CONDITIONAL`** — clears the (paper) deployment bar; CONDITIONAL
  means at least one gate WARNed — resolve it before scaling.
- **`FRAGILE`** — a gate FAILed; the edge is illusory / curve-fit / path-bound.
- **`NON_VIABLE`** — a MOFP hard kill-switch tripped (ruin / toxic concentration);
  an absolute floor that overrides everything else.
- **`INCONCLUSIVE`** — no protocol produced an evaluable verdict (usually too few
  trades / too little history).

The **`tearsheet`** path points to `machine/robustness.json` — the full folded
result embedding every protocol's granular detail (the certification of record).
For the self-contained inline-SVG **HTML** tear-sheet, run `breakq wfocv` on the
same params and read `human/tearsheet.html`.

Exit code is `0` when deployable, `1` otherwise — so it can also gate a
promotion / CI pipeline. If `verdict` is `FRAGILE`/`NON_VIABLE`, send the failure
back through `quant-micro-validator` to read the specific reason and keep tuning.
