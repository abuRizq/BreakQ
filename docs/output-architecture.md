# Output Architecture — Separation of Consumption Concerns

> Status: **active** (replaces the legacy flat `output/` dump as of 2026-06-13).

## The problem it replaces

The legacy engine wrote every backtest artifact flat into `output/`, keyed only
by a timestamp embedded in the filename:

```
output/backtest_trades_20260613T145822Z.csv
output/backtest_equity_20260613T145822Z.csv
output/analysis_20260613T145822Z.md
output/ledger/backtest_20260613.jsonl        # per-DAY, shared across all runs
```

Hundreds of files accumulated in one directory (the repo had grown to 145 CSVs /
72 MB). Three distinct readers were forced to share one undifferentiated pile:

- **A human** opening `output/` faced cognitive overload — no run boundaries.
- **An agent** could not load a run without globbing and pattern-matching stamps,
  and a single trades CSV (hundreds of rows) crowded its context window.
- **An ML pipeline** had no stable, run-scoped contract to consume.

A latent correctness bug compounded it: the ledger was keyed **per day**, so every
run on a given date appended to one shared file. A 153-trade run's "signal
quality" analysis aggregated the *whole day's* ~12 k signals.

## The principle

**Every artifact is engineered for exactly one consumer, and routed to a tier
named for that consumer.** A run is no longer a scatter of timestamped files; it
is one self-contained directory.

```
runs/
  index.jsonl                      append-only registry, one line per run
  latest.json                      pointer to the most recent run
  <run_id>/                        run_id = UTC stamp, e.g. 20260613T145822Z
    manifest.json                  identity: engine version, full config snapshot,
                                   universe, period, metrics, artifact map
    machine/                       ── THE MACHINE (ML) ──
      trades.csv                   raw, immutable, granular. No human/agent reads
      equity.csv                   these by eye; they feed data pipelines.
      ledger.jsonl                 the full signal-lifecycle vector ledger, PER RUN
    agent/                         ── THE AGENT (LLM) ──
      summary.json                 ~4 KB aggregated telemetry: headline metrics,
                                   verdict, breakdowns, funnel, recommendations.
                                   Drops into a context window without noise.
    human/                         ── THE HUMAN (PM) ──
      report.md                    full narrative analysis (the deep dive)
      dashboard.html               self-contained executive cover page with an
                                   inline-SVG equity curve — no JS, no deps
```

### Why this fixes each failure

| Failure | Fix |
| --- | --- |
| Human cognitive overload | One directory per run; `human/` holds only narrative + a one-glance dashboard. |
| Agent context blindness | `agent/summary.json` is aggregated-only and ~4 KB; the agent never loads raw trade rows. Discovery is O(1) via `index.jsonl` / `latest.json`. |
| Unusable for ML | `machine/` is a stable, run-scoped contract: same filenames every run, raw and immutable. |
| Per-day ledger aggregation | The ledger now lives at `machine/ledger.jsonl`, **per run** — signal-quality analysis describes exactly that run. |

## Where it lives

- `breakq/artifacts/workspace.py` — `RunWorkspace`: the dir tree, tier paths,
  `manifest.json`, and the `index.jsonl` / `latest.json` discovery index.
- `breakq/artifacts/summary.py` — `build_agent_summary` (the agent tier).
- `breakq/artifacts/dashboard.py` — `build_dashboard_html` (the human tier;
  dependency-free inline SVG).
- `breakq/artifacts/finalize.py` — `finalize_backtest`: writes all three tiers +
  manifest in one call. Called by `cli.py::cmd_backtest`.
- `BacktestAnalyzer.from_run(run_dir)` reads the machine tier back.

The workspace is created **before** the run so the ledger streams into
`machine/ledger.jsonl` live; `finalize_backtest` materializes the rest after.

## Live modes

Continuous modes (`scan` / `run` / `paper`) have no discrete "run", so they keep
appending to a per-day session log under `sessions/` (`LedgerConfig.path_template`
= `sessions/{mode}/ledger_{date}.jsonl`; alerts → `sessions/signals.jsonl`). The
three-tier workspace is a backtest concept.

## Migration & back-compat

- `scripts/migrate_legacy_output.py` folds old flat `output/` runs into `runs/`,
  rebuilding all three tiers from the CSVs.
- `scripts/backtest_analyzer.py` and `BacktestAnalyzer` still **read** the legacy
  flat layout as a fallback, so old run ids remain analyzable.
- `PathsConfig.output_dir` is retained for that read-only fallback only;
  production no longer writes there.

## Invariants

This overhaul touches only output routing — **not** `signals/`,
`risk/governor.py`, `fundamentals/`, or the backtest fill logic — so the
no-lookahead guarantees are unchanged. The per-run ledger is still built from
bars ≤ *i* exactly as before; only its file destination moved.
