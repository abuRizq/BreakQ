---
name: run-backtest-analyzer
description: Run, analyze, and report on BreakQ backtest results. Use when asked to analyze a backtest, generate or read a backtest report, grade strategy performance, compare two backtest runs, inspect drawdowns / R-multiple / signal quality, read a run's summary.json, or open the human dashboard. Covers the run-workspace layout under runs/<run_id>/ (machine / agent / human tiers).
---

# Run the BreakQ Backtest Analyzer

Since the *Separation of Consumption Concerns* overhaul, **every `breakq backtest`
writes a self-contained run workspace** — the analysis is generated *for* you at
backtest time, routed to three consumer tiers:

```
runs/<run_id>/
  machine/   trades.csv · equity.csv · ledger.jsonl   ML / data pipelines (raw, immutable)
  agent/     summary.json                              LLM context (compact telemetry, ~4 KB)
  human/     report.md · dashboard.html               portfolio manager (narrative + visual)
  manifest.json                                        run identity + full config snapshot
runs/index.jsonl · runs/latest.json                   O(1) discovery (no globbing)
```

As an agent, **read `agent/summary.json`** — it has the headline metrics, verdict,
per-strategy/symbol/direction breakdowns, signal funnel, and recommendations
without the per-trade rows that would blow your context. The full narrative is
`human/report.md`; the raw data for ML is `machine/`.

It is driven by **`.claude/skills/run-backtest-analyzer/driver.py`**, which
discovers runs, shows the right tier, generates fresh runs, and compares.

**All paths below are relative to the repo root (`D:\projects\BreakQ`). Run from there.**

## Prerequisites

Python 3.11+ with the project deps (numpy, pandas, PyYAML, requests, rich):

```bash
python -m pip install -r requirements.txt
```

No build step. No plotting deps required — the dashboard is dependency-free
(inline SVG). CLAUDE.md prefers a `.venv`; the global interpreter works too
(substitute `.venv/Scripts/python` for `python`).

## Run (agent path)

The driver is the primary entry point. Every command below was run this session.

```bash
# List runs newest-first (from runs/index.jsonl); also lists legacy flat runs
python .claude/skills/run-backtest-analyzer/driver.py --list

# SHOW the latest run = print its agent summary.json (headline, verdict, recs)
python .claude/skills/run-backtest-analyzer/driver.py

# Show a specific run by id
python .claude/skills/run-backtest-analyzer/driver.py --stamp 20260612T142642Z

# Print the full human report.md (the narrative) to stdout
python .claude/skills/run-backtest-analyzer/driver.py --report --stamp 20260613T172021Z

# Generate a fresh run (offline synthetic — no network), then show its summary.
# The backtest itself writes all three tiers; the driver just echoes the summary.
python .claude/skills/run-backtest-analyzer/driver.py --fresh

# Fresh run using the validated production config (uses cached market data)
python .claude/skills/run-backtest-analyzer/driver.py --fresh --config config/backtest-fundamentals.yaml

# Compare two runs side-by-side (no args = latest vs previous; or pass two ids)
python .claude/skills/run-backtest-analyzer/driver.py --compare
python .claude/skills/run-backtest-analyzer/driver.py --compare 20260613T171538Z 20260613T172021Z
```

With `--fresh`, unknown flags (`--symbols`, `--bars`, `--start`, `--end`, …) are
forwarded to `breakq backtest`. `--no-monte-carlo` skips the MC sim.

## Generate a run directly (no driver)

A backtest emits the whole workspace on its own:

```bash
python -m breakq backtest --provider synthetic --symbols ALPHA,BETA --bars 4000
# -> prints: run workspace -> runs\<run_id>  (machine / agent / human tiers + manifest)
```

### Direct invocation (library)

Build an analyzer straight from a run workspace:

```bash
python -c "from breakq.backtest.analyzer import BacktestAnalyzer; a=BacktestAnalyzer.from_run('runs/20260613T171538Z'); print(a.run_id, a.equity_summary()['sharpe']); print(a.by_symbol())"
```

`from_run` reads `machine/{trades,equity}.csv` + `machine/ledger.jsonl`.
`BacktestAnalyzer` also exposes `by_strategy/by_direction/by_exit_reason()`,
`r_distribution()`, `monte_carlo()`, `signal_funnel()`, `score_vs_outcome()`,
`feature_correlation()`, and `generate_report()`.

## Re-analyze a run (raw CLI)

To regenerate a report with custom options, or to analyze a **legacy flat run**
(pre-overhaul, still under `output/`):

```bash
python scripts/backtest_analyzer.py 20260613T172021Z --runs-dir runs --no-monte-carlo
```

`resolve_paths` tries `runs/<id>/machine/` first, then falls back to the legacy
`output/backtest_*_<id>.csv` layout, so old run ids keep working.

## Migrate legacy artifacts

Fold pre-overhaul flat `output/` runs into the new tree (rebuilds all tiers):

```bash
python scripts/migrate_legacy_output.py --limit 3 --with-ledger   # try a few first
python scripts/migrate_legacy_output.py                            # migrate all (copy)
python scripts/migrate_legacy_output.py --move                     # move (delete originals)
```

## Gotchas

- **Read `agent/summary.json`, not the trades CSV.** It is the tier built for an
  LLM: ~4 KB, aggregated only. `machine/` is for ML pipelines — large and not
  meant to be read by eye.
- **The ledger is now PER-RUN** (`runs/<id>/machine/ledger.jsonl`), so the
  signal-quality sections describe exactly that run. (The legacy system used a
  per-DAY shared ledger that mixed unrelated runs — that bug is fixed
  structurally.) Migrated legacy runs skip the ledger by default for the same
  reason; pass `--with-ledger` to copy the day-aggregated file anyway.
- **A zero-trade backtest writes only `machine/equity.csv` + manifest** — the
  agent/human tiers are skipped (nothing to analyze). The driver's `--list` only
  surfaces runs that have a manifest.
- **Sections disappear when data is thin:** Monte Carlo needs ≥5 trades; the
  ledger sections (score-vs-outcome, feature correlation) need ≥10 matched
  signal/outcome pairs.
- **Metrics are annualized for 4h bars** (`BARS_PER_YEAR = 2190`). Pass
  `bars_per_year=` to the `BacktestAnalyzer` constructor for other timeframes.
- **Max-Drawdown icons reflect severity now.** Green = shallower than −20%, red =
  deeper; in `--compare`, a shallower drawdown in run B correctly shows green.
  (Both were previously miscolored.)
- **Emoji + Windows console:** the scripts force stdout to UTF-8. Reading the
  saved `.md`/`.json` is always clean; only live console piping through a
  non-UTF-8 codepage risks mojibake.

## Troubleshooting

- `no run found for <id> under runs/<id>/machine/ or output/` — wrong id or a
  trade-less run. Run `--list` to see valid ids, or `--fresh` to make one.
- `No runs in runs/. Generate one: …` — empty `runs/`. Use `--fresh`.
- `ModuleNotFoundError: No module named 'pandas'` (or numpy) — deps missing; run
  the `pip install -r requirements.txt` from Prerequisites.
- `--fresh` hangs/errors fetching data — the default `--fresh` is offline
  (synthetic) and never touches the network; only `--config
  config/backtest-fundamentals.yaml` needs market data/cache. Drop `--config`
  for a guaranteed-offline run.
