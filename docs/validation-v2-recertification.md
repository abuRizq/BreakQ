# Validation Stack v2 — re-certification of the production books (2026-07-10)

The Validation Stack v2 (`breakq validate`) replaced the four legacy protocols
(QSIM / MOFP / WFO-CV / Robustness Framework) on 2026-07-10. The shipped books
were certified by the OLD system; this memo re-runs them through the NEW one
and records both verdicts side by side.

Runs: `--level standard` with `--set validation.standard.permutations=100
--set validation.standard.random_entry=60` (trimmed Monte-Carlo budgets;
p-value resolution ~0.01, ample for the 0.05 gates), real cached Binance
history, ~290 backtests per book, n_jobs=3.

**How to read a downgrade.** The new system is strictly harder in specific,
known ways — a changed verdict is *information about the strategy*, not a bug
in either system:

- PSR/DSR now gate on **HAC (autocorrelation-adjusted) standard errors**; an
  equity curve with serial correlation loses significance it never really had.
- The DSR's `n_trials` is now the **effective search breadth** (optimizer
  ledger / grid / declared — whichever is largest) instead of a fixed 20.
- The walk-forward seam is **purged** (no trade straddles IS/OOS) and fold
  evidence is judged with **paired statistics**, not a ratio of means.
- CPCV paths are **combinations without replacement** (the old bootstrap
  top-up double-counted blocks).
- Two whole evidence axes are NEW: **Monte-Carlo permutation tests /
  random-entry nulls** (does the PnL need the real temporal sequence and the
  real entries?) and **execution/data stress** (does the edge survive 2x
  frictions and imperfect data?).
- INCONCLUSIVE is a first-class outcome: a book whose evidence is too thin to
  judge is no longer waved through.

**Policy** (per the approved rebuild plan):
- **CERTIFIED / APPROVED** — keep deployed status.
- **PROVISIONAL** — stays deployed, flagged for review; read the WARN gates.
- **REJECTED / VETOED** — back through the optimizer loop before next deploy.
- **INCONCLUSIVE** — gather the missing evidence (more history / more trades)
  before drawing any conclusion.

Old run artifacts under `runs/` are untouched for audit.

## Results

| config | old verdict (system) | new verdict | score | what moved the needle |
|---|---|---|---|---|
| backtest-fundamentals.yaml | INSTITUTIONAL_GRADE (WFO-CV) / IMMUNE (QSIM) | **APPROVED** | 79.0 | all 8 suites pass hard gates; capped at 79 by one critical WARN: the edge is mildly negative in the lo_vol_down regime (32% of history, Sharpe −0.07) |
| ftmo-hybrid-live.yaml | ROBUST 80 (framework) / IMMUNE (QSIM) | **REJECTED** | 49.0 | asset FAIL (book breaks without DOGEUSD or NERUSD) + data FAIL (edge flips negative under OHLC noise: median retention −0.33) |
| portfolio-v2-hybrid-live.yaml | CERTIFIED 83.6 (framework) | **CERTIFIED** | 89.6 | clean across the board; only a data-stress WARN a hair under the line (retention 0.486 vs 0.50) |
| ftmo-conservative.yaml | IMMUNE (QSIM) | **APPROVED** | 79.0 | all hard gates pass; capped by an overfit WARN: observed max-DD worse than 96% of trade reorderings (loss clustering) |
| live-breakout-conservative-session-orb.yaml | CERTIFIED 83.1 (framework) | **APPROVED** | 79.0 | all hard gates pass; same loss-clustering WARN (p5 of reorderings) |

_Not re-run here_: `ftmo-live.yaml` / `ftmo-aggressiveMT5Live.yaml` (require a
live MT5 terminal for their data feed), and the research-basis books
(`backtest-futures`, `live-breakout-aggressive*`, `ftmo-aggressive`,
`ftmo-2h-research`, `portfolio-hybrid-live` v1) — run them with
`python scripts/validate_stack.py --config <yaml> --level standard` as needed.

## Per-book notes

### backtest-fundamentals — APPROVED 79.0 (`runs/20260710T211036Z`)
The flagship is statistically excellent under the harder lens: HAC-gated
significance 99.7; temporal mean OOS Sharpe **2.04 vs IS 1.95** (no
degradation, Wilcoxon p=0.66, 83% of folds positive, 6 usable folds);
permutation p=0.0099 (0/100 permuted worlds match it); random-entry null
p=0.016; **CPCV: 100% of 495 recombined paths profitable**, median path
Sharpe 1.58; parameter plateau 97.7; survives 3x frictions. The single cap:
the regime breakdown flags a mildly negative edge in the low-vol downtrend
regime — a known property of breakout books in chop (see
`scripts/regime_breakdown.py`, 2026-06-21), now formally on the record. It
misses CERTIFIED only on that WARN; everything the old system certified is
confirmed, at higher evidentiary standards.

### ftmo-hybrid-live — REJECTED 49.0 (`runs/20260710T213303Z`)
The most consequential downgrade, and exactly the kind the rebuild exists to
surface. The *signal* is real — permutation p=0.0099, random-entry p=0.016,
98.6% of CPCV paths profitable — but the book is **fragile on two axes the
old system never tested**:

1. **Data stress FAIL**: under seeded OHLC noise (±25% of each bar's true
   range) the median stressed Sharpe is **−0.53** (retention −0.33) while bar
   drops (0.98) and a symbol outage (1.01) are harmless. The entries are
   reading precise price levels a live CFD feed will not reproduce exactly —
   consistent with the book's documented knife-edge posture (r 0.0125 on the
   sizing frontier, worst day −4.89%).
2. **Asset FAIL**: dropping either DOGEUSD or NERUSD flips the remaining book
   unprofitable, even though headline concentration is low (top share 15.7%,
   HHI 0.11) — the marginal contribution of those legs is load-bearing.
3. Also on record: plateau ratio 0.575 (WARN, most sensitive:
   `strategies.breakout.max_width_atr`) and max-DD worse than 100% of trade
   reorderings (loss clustering).

**Action per policy**: back through the optimizer loop before the next live
deployment; the buffered r 0.0115 dial and a universe-robustness pass are the
obvious first moves. The demo-soak gate already attached to this family
stands.

### portfolio-v2-hybrid-live — CERTIFIED 89.6 (`runs/20260710T220431Z`)
The newest, most process-disciplined book (pre-registered rounds, honest
n_trials, per-family holdouts) is also the one the harder system likes most —
CERTIFIED with a higher score than the old framework gave it (89.6 vs 83.6).
Only flag: data-stress retention 0.486, a hair under the 0.50 pass line
(WARN, non-critical). Its pre-existing demo-soak gate (E-leg holdout ratio
floors) is unrelated to this verdict and stands.

### ftmo-conservative — APPROVED 79.0 (`runs/20260710T222358Z`)
All hard gates pass with big margins (significance 99.8, temporal 95,
parameter 98.2, survives 3x frictions). Capped by the free trade-order
permutation null: the observed max drawdown is worse than 96% of random
reorderings of the same trades — the losses cluster (correlated
same-direction entries), which is precisely the crash-tail anatomy the
correlation governor exists for. Deployed status unchanged.

### live-breakout-conservative-session-orb — APPROVED 79.0 (`runs/20260710T224414Z`)
Same shape as the conservative book: everything passes (temporal 90,
parameter 98.6 — with `session_orb.range_bars=4` correctly reported as
un-perturbable within the ±20% integer box rather than silently skipped),
capped by the same loss-clustering WARN (p95). The family demo-soak caveat
recorded at certification stands.

## Calibration observations

- Three books cap at exactly 79.0 — the critical-WARN ceiling working as
  designed: WARN-grade evidence in significance/overfit/temporal cannot reach
  CERTIFIED regardless of how strong the other suites are.
- The loss-clustering (drawdown-ordering) WARN fires on three breakout books.
  It is a *real, shared* property of the strategy family (correlated
  same-direction clusters), not noise — treat it as a standing observation
  unless the governor's heat cap is retuned.
- The regime WARN (lo_vol_down) on the flagship formalizes the 2026-06-21
  regime-breakdown finding. It is descriptive; the gate threshold
  (`validation.temporal.regime_warn_sharpe = 0.0`) can be revisited if it
  proves noisy across books.
- No verdict weights or bands were tuned after seeing these results — the
  defaults shipped with the rebuild produced sensible, explainable orderings
  on the first pass.
