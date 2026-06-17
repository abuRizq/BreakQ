# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

BreakQ is a quantitative trading **signal engine** (research/educational; execution is simulated only). It scans market data, fires scored breakout setups, and runs them through an event-driven portfolio backtester or a live paper trader. The README is the authoritative reference for the *strategy math* and the validated results; this file covers commands, architecture, and invariants.

## Commands

Setup (Windows / PowerShell):
```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m pip install -e .   # optional: enables the `breakq` console command
```

Run the engine (`breakq <cmd>` and `python -m breakq <cmd>` are identical):
```powershell
breakq scan                                              # one scan of the universe
breakq run --poll 300                                    # continuous scan loop
breakq paper --config config/paper-demo.yaml             # live paper trading (state persists)
breakq backtest --config config/backtest-fundamentals.yaml   # the validated production combo
breakq backtest --provider synthetic --symbols ALPHA,BETA --bars 4000   # offline, deterministic
breakq qsim --config config/backtest-fundamentals.yaml   # QSIM anti-overfitting matrix (see below)
breakq qsim --config config/backtest-fundamentals.yaml --quick   # fast reduced-budget QSIM pass
breakq fitness --config config/backtest-fundamentals.yaml   # MOFP multi-objective fitness/health verdict
breakq fitness --config new.yaml --baseline config/backtest-fundamentals.yaml   # trade-off veto vs a baseline
breakq wfocv --config config/backtest-fundamentals.yaml  # WFO-CV hybrid cross-validation & temporal isolation
breakq wfocv --config config/backtest-fundamentals.yaml --quick   # fast reduced-budget WFO-CV pass
breakq robustness --config config/backtest-fundamentals.yaml   # unified Robustness Framework (QSIM+MOFP+WFO-CV → one verdict)
breakq robustness --config config/backtest-fundamentals.yaml --quick --protocols qsim,mofp   # fast subset
breakq news                                              # inspect fundamental/news state
```

Tests (268 tests; pytest is configured in `pyproject.toml`, `testpaths=["tests"]`):
```powershell
.\.venv\Scripts\python -m pytest                         # full suite
.\.venv\Scripts\python -m pytest tests/test_backtest.py  # one file
.\.venv\Scripts\python -m pytest tests/test_signals.py::test_no_lookahead_for_all_strategies   # one test
```

There is **no configured linter/formatter** (no ruff/black/flake8/mypy config). Match surrounding style.

CLI flags override config for any run: `--provider`, `--symbols`, `--timeframe`, `--min-score`, `--bars`, `--equity`, `--start/--end` (YYYY-MM-DD), `--no-fundamentals`, `--no-cache`, `--detailed`.

## Architecture

### Clean Architecture layering
The `breakq/` package is organized into strict Clean Architecture layers; **dependencies point inward only** — `interface → application → domain ← shared`, and `infrastructure → domain`; **application and infrastructure never import each other** (they connect via domain ports + the composition root). This is enforced structurally and the full 242-test suite stays green; the no-lookahead invariant is unchanged.

- **`breakq/shared/`** — pure config dataclasses (`config.py`) + timeframe math (`timeframes.py`); stdlib only, imports nothing else in `breakq`.
- **`breakq/domain/`** — enterprise rules, **no IO/framework imports** (pandas/numpy/stdlib only): `models.py` (Signal/Position/Trade), `signals/` (strategies, features, scoring), `risk/` (sizing, governor), `execution/` (portfolio, simulator, TCA), `telemetry/` (ledger row builders + the `NullLedgerWriter` no-op), `identity.py`, `fundamentals.py` (the `NullFundamentalGate` null-object), and `ports.py` — the abstractions the outer layers implement (`DataProvider`, `Notifier`, `LedgerSink`, `SignalStorePort`, `FundamentalGate`).
- **`breakq/application/`** — use cases / orchestration: `backtest/`, `scanning/` (the live scanner + paper trader), `artifacts/` (run-workspace output tiers), the `qsim/` / `mofp/` / `wfocv/` validation protocols, and `robustness/` — the shared validation **kernel** (one verdict vocabulary + `BaseHarness` + baseline-snapshot, which qsim/wfocv now build on instead of cross-importing each other) plus the unified **Robustness Framework** facade that folds all three protocols into one verdict. Depends only on domain + shared.
- **`breakq/infrastructure/`** — adapters implementing the ports; the **only** place with `requests`/`sqlite3`/`yaml`/file IO: `config_loader.py` (YAML load), `data/` (providers), `store/` (SQLite), `ledger/` (JSONL writer/reader), `alerts/` (sinks), `fundamentals/` (the `FundamentalFilter` gate + news/calendar sources).
- **`breakq/interface/`** — `cli.py`: the CLI **and composition root** that builds the concrete infrastructure adapters and injects them into the application use-cases.

**Path references below use the short module name within its layer.** Three relocations are non-obvious: the former top-level `engine/` is now `application/scanning/`; `config.py` split into `shared/config.py` (dataclasses) + `infrastructure/config_loader.py` (`load_config`); and the former `ledger/` split into `domain/telemetry/` (pure row builders/schema) + `infrastructure/ledger/` (the file writer/reader). The `breakq <cmd>` entry point and all behavior are unchanged.

### One shared signal pipeline (the core invariant)
Live scanning and backtesting run the **exact same signal code path** — this is the central design guarantee and the reason results are trustworthy. The pipeline, in order:

1. `signals/features.py::enrich(df)` — adds shared causal features (EMA-200 trend, ATR, ADX/DI, RSI, volume z-score, NATR rank, 63-bar risk-adjusted velocity) once per (symbol, frame).
2. `Strategy.compute(fdf) -> (long_mask, short_mask, frame)` — vectorized boolean masks; `True` at bar *i* means the setup fired on the close of bar *i* using bars ≤ *i* only.
3. `Strategy.components(fdf, i, direction)` — evaluated lazily only at fired bars; returns normalized [0,1] quality components.
4. `signals/scoring.py::rs_rank` (cross-sectional relative strength across the universe) + `build_signal` → composite weighted score (0–100) + A/B/C/D grade.
5. Gates: fundamental/news veto → `risk.min_score` cutoff → (live only) per-(symbol,strategy,direction) cooldown.

`engine/scanner.py` evaluates **only the last closed bar** of each symbol and emits live signals. `backtest/engine.py` evaluates **every bar** (`_collect_signals`), then replays them through an event-driven portfolio loop. Same `enrich`, same `compute`, same `components`, same scoring.

### Strategies (`signals/`)
`Strategy` ABC in `signals/base.py`; concrete strategies register in `signals/__init__.py::REGISTRY` — currently **just `breakout`** (`DonchianBreakout`). The constructor merges params over `DEFAULTS` and **raises on unknown param names** (typos fail loudly, not silently); each strategy adds its own prefixed columns to the frame. Every `components()` must emit the shared scoring vocabulary `trend / velocity / volume / quality / structure` — here `velocity` is an ADX-derived *score component*, not a separate strategy.

`DonchianBreakout` (`signals/breakout.py`) fires on the first close beyond the prior `lookback`-bar Donchian channel (shifted one bar so a bar can't define its own breakout level), confirmed by a volume z-score surge and an established-or-rising ADX, optionally gated by the EMA-200 trend filter, and rejecting setups whose pre-breakout channel is wider than `max_width_atr` ATRs (tight bases store more energy). `_fresh()` keeps only the first bar of each consecutive run so a sustained breakout fires once.

> The earlier `velocity`/`momentum`/`squeeze` strategies and the Market Period Classifier (`signals/period.py`) were **removed** (see `git log`, branch `feat/cleanup-signals`). The README's velocity/period/squeeze sections and the multi-strategy "3-way combo" results predate that cleanup — treat them as historical; the live engine is breakout-only.

### Backtest event loop (`backtest/engine.py`)
- A signal fired on close of bar *i* fills at the **open of bar i+1** with adverse slippage; the entry bar is then immediately managed (a stop can trigger the same bar). When stop and target both fall in one bar, the **stop is assumed to fill** (pessimistic).
- Portfolio-level: `risk.max_open_positions` cap **plus** `risk/governor.py::PortfolioGovernor` (correlation-aware heat cap `H=sqrt(w'Cw)` + a rolling realized-loss circuit breaker). The governor is off by default (`max_portfolio_heat: 0`).
- `_SymbolData` holds numpy arrays for hot-loop bar access (incl. each symbol's median ATR, the TCA volatility-proxy denominator).

### Supporting subsystems
- `execution/` — `Portfolio` (accounting) + `ExecutionSimulator` (gap-aware bar fills: stop → TP1 scale-out + breakeven → final target → chandelier trail). Slippage is either the legacy static `slippage_bps` **or**, when `execution.tca.enabled`, the **TCA** model (`execution/tca.py::TCAModel`): an institutional Almgren-Chriss square-root market-impact estimate `impact_bps = gamma·vol_ratio·sqrt(participation)` (`vol_ratio = clip(ATR/median_ATR, vol_ratio_cap)`), a hard `max_participation_rate` ceiling that **REDUCEs** an oversized entry to a capacity-limited partial fill (rather than charging runaway slippage), and asymmetric costs — makers (limit/TP) pay a baseline spread and must strictly *pierce* the level, takers (stop/market) pay spread + full impact, and a stop gap pays impact × a *fixed* `gap_multiplier`. Order size is scaled to `simulated_capital` so capacity is stress-tested independently of the backtest's nominal equity. **Off by default** (legacy fills are bit-for-bit unchanged); the entry/exit impact bps and `partial_fill_reduction` flag are logged to the ledger. TCA's median-ATR denominator is a friction *calibration*, not part of the causal signal path, so the no-lookahead signal guarantees are unaffected.
- `risk/sizing.py` — ATR stops (entry ∓ `stop_atr_mult`×ATR), R-multiple targets, fixed-fractional sizing capped at `max_position_pct`.
- `data/` — `binance` (public, no key), `yahoo`, `synthetic` providers (`data/base.py::DataProvider` interface, optional `start`/`end` slicing). All return **closed bars only**; `CachedProvider` wraps them with a CSV cache for backtests.
- `fundamentals/` — optional pre-trade gate (event-blackout calendar + recency-decayed news sentiment), **off by default**; pluggable news sources (`cryptocompare`/`file`/`none`).
- `ledger/` — append-only buffered JSONL "analytical ledger" recording each signal's full lifecycle (`QUALIFIED`/`VETOED`/`BLOCKED_*`/`FILLED`/`TP1`/`TRAILING`/terminal) with a feature snapshot. **Distinct from** `store/db.py`, the SQLite store (signals, trades, positions, kv) that backs live dedup-cooldown and persistent paper-trader state.
- `artifacts/` — output routing (**Separation of Consumption Concerns**; see `docs/output-architecture.md`). Each backtest is one self-contained workspace `runs/<run_id>/` with three consumer tiers: `machine/` (raw `trades.csv`/`equity.csv`/`ledger.jsonl` for ML), `agent/` (`summary.json`, ~4 KB compact telemetry for an LLM), `human/` (`report.md` + dependency-free `dashboard.html`). `manifest.json` snapshots the run + full config; `runs/index.jsonl`/`latest.json` give O(1) discovery. `RunWorkspace` owns the layout; `finalize_backtest` (called by `cmd_backtest`) writes all tiers; `BacktestAnalyzer.from_run(dir)` reads them back. **The ledger is now per-RUN** (`machine/ledger.jsonl`), not per-day. Live modes (scan/run/paper) stream to `sessions/` instead. Legacy flat `output/` is read-only fallback; migrate with `scripts/migrate_legacy_output.py`.

### QSIM — anti-overfitting firewall (`breakq/qsim/`)
The **Quantitative Stress-test & Structural Immunity Matrix** is a meta-analysis that re-runs the **same** backtest pipeline under adversarial inputs to separate real edge from curve-fit luck. `QSIMHarness` (`harness.py`) is the single execution surface; each engine stresses exactly one input axis and returns an `EngineReport` (PASS/WARN/FAIL/SKIP + score + telemetry, in `result.py`):
- **Parameter Perturbation** (`perturbation.py`, the Fragility Scanner) — jitters the *tuned* knobs ±noise (joint Monte-Carlo + per-param 1-D sweeps) and checks the edge sits on a robust plateau (high profitable-rate, low dispersion), not an over-fit needle. By default it probes only params *explicitly set* in `strategies:` (the real curve-fit surface; see `numeric_params`).
- **Walk-Forward Degradation** (`walkforward.py`, the Lookahead Detector) — slices history into anchored/rolling folds, evaluates each IS window vs its immediately-following OOS window (re-run independently so no leak), and fails on OOS collapse or low walk-forward efficiency `WFE = mean(OOS)/mean(IS)`.
- **Leave-One-Out** (`loo.py`, the Asset-Bias Shield) — drops each asset in turn; the alpha must survive every drop (remaining PF ≥ floor, net-positive) and no single asset may own more than `max_pnl_share` of total positive PnL (Herfindahl concentration).
- **Statistical Significance** (`significance.py`, the Noise Filter) — hard trade-count floors (portfolio **and** per-leg, catching thin overlays), a one-sided t-test that mean R-multiple > 0, and a bootstrap CI. Reads the baseline trades; no re-run.

`QSIMMatrix` (`matrix.py`) runs the baseline once, then all four engines, and folds them into one overall verdict with a strict **worst-wins** rule (IMMUNE / CONDITIONAL / FRAGILE). `report.py` renders a rich console table and writes a `mode="qsim"` run workspace (`machine/qsim.json`, `agent/qsim_summary.json`, `human/qsim_report.md` + manifest, registered in `runs/index.jsonl`). Configured via the `qsim:` section (`QSIMConfig` and friends in `config.py`); `breakq qsim` exits non-zero on FRAGILE so it can gate CI. Because every engine runs through the production `Backtester`, QSIM speaks about the deployed strategy and preserves the no-lookahead invariant (strict bit-level causality stays covered by the signal tests). Validate the firewall itself with `scripts/validate_qsim.py` (runs the full matrix on the production combo).

### MOFP — multi-objective fitness supervisor (`breakq/mofp/`)
The **Multi-Objective Fitness & Penalty Engine** is the firewall against **Metric Tunnel Vision** (Goodhart's Law): an optimizer maxing one headline number (return/Sharpe) while silently wrecking other pillars (win rate, drawdown duration, trade frequency). Where QSIM asks *"is the edge real or curve-fit?"*, MOFP asks *"is the strategy holistically viable, or did we sacrifice a pillar to chase the target?"* It is a **pure evaluator** — `FitnessInputs.from_result` (`metrics.py`) distils any object exposing `.metrics`/`.trades`/`.equity` (a `BacktestResult` or QSIM `EvalResult`) into a decoupled view, so MOFP never re-implements or couples to the backtest engine. Three sub-systems:
- **Composite Fitness Score 0–100** (`scoring.py`) — three weighted categories, each blended from normalized (saturating-ramp) sub-metrics so a strategy can only score highly by being *balanced*: **growth** (CAGR, profit factor), **capital protection** (max-drawdown depth, drawdown duration via `longest_drawdown_bars`), **operational health** (win rate, avg R, trade frequency — frequency punishes extreme inactivity and softly penalizes over-trading).
- **Trade-off Degradation Penalties / the Veto System** (`penalties.py`) — given a *baseline* and a *new* result, scores how far each pillar degraded beyond tolerance; a degradation coinciding with a headline *improvement* (the Goodhart fingerprint) is amplified (`goodhart_amplifier`). The aggregate penalty (0–1) discounts the fitness score and flips the verdict to `REJECTED` past `reject_threshold`.
- **Hard Kill-Switches / Operational Floors** (`killswitch.py`) — absolute gates (max-drawdown ruin, win-rate floor, toxic profit concentration — top-asset share of positive PnL, only applied with ≥`min_assets_for_concentration` assets — and net-unprofitability) that force the score to 0 / `NON_VIABLE` regardless of PnL.

`MOFPEngine.evaluate` (`engine.py`) combines them with strict precedence (kill-switch → penalty discount → score band) into one explainable `FitnessReport` (status `NON_VIABLE`/`REJECTED`/`WEAK`/`ACCEPTABLE`/`HEALTHY` + 0–100 score + A–F grade + per-pillar rationale). `report.py` renders a console scorecard and a `mode="mofp"` run workspace (`machine/mofp.json`, `agent/mofp_summary.json`, `human/mofp_report.md` + manifest, registered in `runs/index.jsonl`). Configured via the `mofp:` section (`MOFPConfig` and friends in `config.py`); `breakq fitness` exits non-zero on `NON_VIABLE`/`REJECTED` so it can gate a promotion/CI pipeline (add `--baseline <cfg>` to enable the trade-off veto). Validate it with `scripts/validate_mofp.py` (must keep the prod combo viable, REJECT a Goodhart trade-off, and mark a toxic result NON_VIABLE).

### WFO-CV — Hybrid Cross-Validation & Temporal Isolation Engine (`breakq/wfocv/`)
The **WFO-CV protocol** is a statistically rigorous validation firewall layered *above* a single backtest. Where QSIM perturbs the *inputs* of one chronological run and MOFP audits its *holistic health*, WFO-CV attacks the most dangerous illusion: that an edge is real when it was a property of **one specific path through history**. Like QSIM it re-runs the **same** production `Backtester` (the no-lookahead/one-pipeline invariant), but it slices by **calendar timestamp** (`WFOCVHarness`, reusing QSIM's decoupled `EvalResult`/`build_strategies`) so a "6-month OOS block" means the same wall-clock span across every asset; every window is re-run **cold and independently** (no warm indicator state crosses a boundary). Three engines + a reporting engine:
- **Overlapping Walk-Forward Optimizer** (`walkforward.py`, the Temporal Validator) — overlapping rolling/expanding **24m→6m train→OOS folds** advanced 6m at a time (`windows.py`); the edge must hold **positive expectancy** and survive **structural degradation** (walk-forward efficiency `WFE = mean(OOS)/mean(IS)`, OOS collapse floor, % positive folds) across sequential unseen phases. Auto-adapts the window months down when the history is shorter than 24+6.
- **Purged K-Fold CV & Bias Audit** (`purged_cv.py`) — purged/embargoed OOS folds (a leakage gap is trimmed at every seam) plus the canonical **Probabilistic Sharpe Ratio** (sample-length + skew/kurtosis haircut) and **Deflated Sharpe Ratio** (multiple-testing/selection-bias haircut: the benchmark is the expected-max Sharpe over ~`n_trials`, variance estimated from cross-fold dispersion). DSR below floor is the over-fit signature → FAIL. PSR/DSR + `norm_ppf` (Acklam) are in `stats.py` (no scipy).
- **Combinatorial Purged CV** (`cpcv.py`, the Path Simulator) — partitions history into `n_groups` purged real blocks, backtests **each block once** (the only place prices are touched), then recombines them into **hundreds-to-thousands of synthetic trajectories**: every `C(N,k)` choice of `test_groups` blocks concatenated chronologically, topped up with seeded **block-bootstrap** resamples to `target_paths`. Reports the OOS **Sharpe/Max-DD distribution** (median, % profitable, p5/CVaR5 tail DD) — proving the alpha is path-robust, not a chronological accident. **Synthetic paths are recombinations of real blocks, never fabricated prices** (the authentic-data mandate).
- **Institutional Reporting & Audit Engine** (`tearsheet.py`) — synthesizes the gates into a console table, a narrative committee memo (`human/wfocv_report.md`), and a **self-contained HTML executive tear-sheet** (`human/tearsheet.html`, inline-SVG distribution histograms + walk-forward degradation/stability matrix + bias log, no JS) plus the machine/agent tiers, in a `mode="wfocv"` run workspace registered in `runs/index.jsonl`.

`WFOCVProtocol` (`protocol.py`) runs the baseline once, drives the three gates, and folds them into one **deterministic 5-level verdict** via `result.grade(worst_gate, robustness_index)`: the worst gate is a hard ceiling, a weighted composite robustness index (0–100) bands within it → **INSTITUTIONAL_GRADE / ROBUST / DEPLOYABLE / WEAK / OVERFIT** (+ INCONCLUSIVE). Configured via the `wfocv:` section (`WFOCVConfig` and friends in `config.py`); `breakq wfocv` auto-fetches enough history to honor the 24/6 windows and exits 0 for INSTITUTIONAL/ROBUST/DEPLOYABLE, 1 for WEAK/OVERFIT so it can gate a promotion/CI pipeline. Validated on real cached data by `scripts/validate_wfocv.py` (certifies the prod combo deployable — INSTITUTIONAL_GRADE). The verdict vocabulary (`PASS/WARN/FAIL/SKIP`, `EngineReport`) comes from the shared robustness kernel (`robustness/result.py`).

### Robustness Framework — the unified validation layer (`breakq/robustness/`)
QSIM, MOFP and WFO-CV each answer a different question about the *same* production strategy (is the edge real? is it holistically healthy? does it survive unseen time?), but historically each was an isolated command with its own verdict vocabulary, harness and run-workspace — and `wfocv` even **cross-imported** `qsim` for the shared bits. The `robustness/` package fixes both halves of that:

- **The shared kernel** (the *abstract* deliverable) — the single source of truth the protocols now build on instead of cross-importing one another: `result.py` (the `PASS/WARN/FAIL/SKIP` vocabulary + `EngineReport` + `worst_verdict`), `harness.py` (the decoupled `EvalResult` view, `build_strategies`/`numeric_params`, and a `BaseHarness` owning the shared *run the production `Backtester` → `EvalResult`* plumbing — `QSIMHarness`'s fractional-`[lo,hi]` slicing and `WFOCVHarness`'s calendar-`[start,end]` slicing are now thin subclasses), and `protocol.py` (the shared `baseline_snapshot`). `qsim`/`wfocv` keep their public import paths via re-export shims, so the no-lookahead invariant and every existing test are untouched.
- **The unified facade** (the *integrate* deliverable) — `framework.py::RobustnessFramework` runs the three protocols over one loaded universe (importing them **lazily** to stay cycle-free), maps each protocol's native verdict onto the shared gate (IMMUNE/HEALTHY/INSTITUTIONAL… → `PASS`; CONDITIONAL/WEAK → `WARN`; FRAGILE/REJECTED/OVERFIT → `FAIL`), and folds the gates into one deterministic 6-level verdict with a strict "worst-gate is a hard ceiling" rule + a weighted composite robustness index: **CERTIFIED / ROBUST / CONDITIONAL / FRAGILE / NON_VIABLE / INCONCLUSIVE**. A tripped MOFP kill-switch is an absolute floor that forces `NON_VIABLE` regardless of the other gates. `report.py` renders a console table and a `mode="robustness"` run workspace (`machine/robustness.json` — embeds every protocol's granular `to_dict`; `agent/robustness_summary.json`; `human/robustness_report.md` + manifest, registered in `runs/index.jsonl`).

Configured via the `robustness:` section (`RobustnessConfig` in `config.py`: `certified_floor`, the default `protocols` list, per-protocol composite `weights`). `breakq robustness` (`--protocols qsim,mofp,wfocv`, `--quick`) auto-bumps the fetch to honor WFO-CV's windows when wfocv is selected, and exits 0 for CERTIFIED/ROBUST/CONDITIONAL, 1 for FRAGILE/NON_VIABLE/INCONCLUSIVE so it can gate a promotion/CI pipeline. Covered by `tests/test_robustness.py` (gate mapping + fold rules + a real-pipeline integration run).

### Configuration (`config.py`)
Typed dataclasses (`EngineConfig` and friends) are the source of truth for defaults; `load_config(path)` deep-merges a YAML file over them. Unknown **config keys** log a warning and are ignored; unknown **strategy params** raise (see above). `strategies` and `score_weights` merge key-by-key.

`config/backtest-fundamentals.yaml` is the **validated production config** (breakout-only: tight-base `max_width_atr: 3.5` + `vol_z_min: 1.5`, with the correlation-heat governor and the TCA execution model both enabled) and is heavily annotated with the OOS reasoning. `config/default.yaml` is the annotated full reference. Changing a strategy default or weight without re-validating across both held-out periods is how this project gets fooled by overfitting — prefer config overrides for experiments.

## Critical invariant: no lookahead

Strict causality is non-negotiable and is enforced by tests, not convention:
- Strategy masks at bar *i* use bars ≤ *i*. `test_signals.py::test_no_lookahead_for_all_strategies` scrambles future bars and asserts past signals are bit-identical; `test_governor.py` and `test_fundamentals.py` carry analogous scramble/future-leak assertions.
- Donchian channels are shifted one bar (a breakout bar can't define its own level); entries execute one bar after the signal.
- Providers drop the forming candle; event-calendar timestamps are published ex-ante so blackouts are causal.

Any change touching `signals/`, `risk/governor.py`, `fundamentals/`, or the backtest fill logic must keep these tests green.

## Research scripts (`scripts/`)

`scripts/` are standalone research/validation programs (`validate_*`, `diagnose.py`, `robust.py`, `weight_check.py`, `ledger_features.py`, …) — **not** part of the `breakq` package and not covered by the test suite. They are the workflow for OOS-validating any strategy/config change before it lands; `scripts/validate_breakout_oos.py` is the canonical true-OOS gate (finer calendar slices across both regimes + drop-best-symbol + by-direction over the full ~7000-bar history). When you tune a parameter, find or write the matching script and confirm the edge holds across both independent periods. `scripts/validate_qsim.py` runs the QSIM firewall on the production combo — a good last gate after any strategy/config change. `scripts/validate_mofp.py` exercises the MOFP health supervisor with synthetic inputs (prod combo stays viable, a Goodhart trade-off is REJECTED, a toxic result is NON_VIABLE). `scripts/validate_tca.py` validates the TCA execution model (square-root concavity, bounded participation-capped slippage, asymmetric maker/taker/gap costs, and a finite/causal prod-combo run under TCA at an institutional AUM). `scripts/validate_wfocv.py` runs the WFO-CV temporal-isolation firewall on the prod combo over REAL cached data (certifies it deployable — INSTITUTIONAL_GRADE).

> NOTE: `validate_qsim.py` and `validate_wfocv.py` were trimmed to prod-combo-only when the extra strategies were removed and currently have leftover bugs (undefined `prod_ok` / `results["production"]` at `main()`'s return); they run the matrix/protocol fine but the final return line needs fixing. The old "fragile/raw-velocity drag must FAIL" negative controls were dropped with those strategies.

## Updating CLAUDE.md

**CRITICAL**: If you make any significant architectural changes, add new core features, introduce new scripts, or substantially alter the existing logic, you **MUST** update this `CLAUDE.md` file to reflect those changes. This file must always represent the current, accurate state of the codebase.
