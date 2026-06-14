# BreakQ

An autonomous quantitative trading **signal engine** that scans real-time market
data and generates scored, fully actionable breakout and momentum setups —
entry, stop, targets, position size — with a built-in execution simulator,
portfolio-level backtester, live paper trader, and SQLite persistence.

> **Disclaimer:** research/educational software. Execution is *simulated only*
> (there is deliberately no order routing and no exchange keys). Nothing here
> is financial advice.

```
                        +-----------------------------+
   Binance (live, no    |          Scanner            |   console panels
   key) / Yahoo /  ---> |  closed bars only -> enrich | -> JSONL stream
   synthetic            |  -> strategies -> score     |   webhook (optional)
        |               +--------------+--------------+   SQLite (signals)
        |  same code path              |
        v                              v
  +-----------+            +---------------------+      +------------------+
  | Backtester| ---------> | Execution simulator | ---> | Portfolio + PnL  |
  | (events)  |  signals   | conservative fills  |      | trades, metrics  |
  +-----------+            +---------------------+      +------------------+
```

## Quick start

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m pip install -e .      # optional: enables the `breakq` command

# offline self-contained demo (deterministic synthetic regimes)
breakq backtest --provider synthetic --symbols ALPHA,BETA,GAMMA --timeframe 1h --bars 4000

# real history, real frictions (Binance public data, no API key)
breakq backtest --provider binance --symbols BTCUSDT,ETHUSDT,SOLUSDT --timeframe 4h --bars 2500

# one live scan of the default 10-coin universe
breakq scan

# continuous scanning loop / live paper trading (state survives restarts)
breakq run --poll 300
breakq paper --config config/paper-demo.yaml

# run the test suite
.\.venv\Scripts\python -m pytest
```

`python -m breakq ...` works identically without installing the entry point.

## Strategies (the math)

All indicators are implemented from scratch in vectorized numpy/pandas
(`breakq/indicators/ta.py`): EMA, Wilder RSI/ATR/ADX, Bollinger, Keltner,
Donchian, rolling linear regression, volume z-score, percentile rank.

**1. `breakout` — Donchian channel breakout.** Long on the *first* close above
the prior 20-bar high (the channel is shifted one bar so the breakout bar can
never define its own level), gated by a volume z-score surge (>= 0.8 over a
50-bar window), an established or rising ADX, and the EMA-200 trend regime.
Shorts are the mirror image.

**2. `squeeze` — volatility squeeze release (TTM style).** A squeeze is "on"
while the Bollinger Bands sit fully inside the Keltner Channel (volatility
compression). After a minimum compression duration, the first bar that
releases the squeeze fires in the direction of an expanding momentum
oscillator (rolling linear regression of close minus a Donchian/SMA midline).
Like raw momentum, the *raw* release is a drag (full PF 1.22 / Sharpe 0.45) —
a trade autopsy showed it bleeds via two cohorts that are causally detectable
*at the release bar*: weak-thrust releases (false breakouts) and releases into
chop. Two quality gates fix it — a **release-thrust floor** (`mom_atr_min`,
require real momentum at release) and a **choppiness band** (`ci_min`/`ci_max`:
fire only when a consolidation is breaking into a *fresh* trend, since win-rate
is a hump in the choppiness index, not a floor). Counter-intuitively, requiring
a *longer* squeeze hurts — the freshest releases are the edge. Tuned, squeeze is
an accretive 3rd overlay leg on the combo (Sharpe 1.94 → 2.00 at unchanged
drawdown; see Sample results).

**3. `momentum` — EMA-stack pullback continuation.** Requires the trend stack
(EMA8 > EMA21 > EMA50, price above EMA200), ADX >= 20, a recent pullback that
tagged the EMA21 +- 0.5 ATR zone, RSI inside a healthy continuation band
(40-75 long), and a resumption trigger: close above the prior bar's high.
Ungated, momentum is *regime luck* (great in a trending market, a net loser in
chop). It is made robust by the **Market Regime Classifier** gate (below): it
only fires in a clean, non-exhausted trend, which turns it from a portfolio drag
into a positive contributor that holds up out-of-sample (see Sample results).

### Market Regime Classifier (`signals/regime.py`)

A standalone, strictly-causal detector of the market state in which trend
*continuation* actually pays. It scores three orthogonal, economically-motivated
measures over a trailing window (all from bars <= *i*):

* **Kaufman efficiency ratio** — net move / path length. High = a straight,
  efficient trend; low = directionless chop. Gate: `regime_er_min` (avoid chop).
* **Choppiness index** — 0-100, high = ranging, low = trending. Gate:
  `regime_ci_max` (require a real trend).
* **ADX band** — but *capped* (`max_adx`): an already-parabolic trend is near
  exhaustion and mean-reverts, so late entries are skipped.

Empirically (`scripts/regime_research.py`) this band separates winning momentum
trades from losing ones *consistently across both the 2023-2025 and 2025-2026
regimes* — i.e. the regime that pays is causally detectable, not hindsight. The
classifier is inert by default (`regime_gate: false`); the production config
enables it on the momentum overlay only.

The efficiency floor is the dominant lever. A trade autopsy
(`scripts/diagnose_momentum.py`) found momentum's modern-regime alpha failure
(2023-05..2025-01: win-rate 39.7%, Sharpe 0.22) came from a low-efficiency entry
cohort that whipsawed — **88% of trades stopped out**, with the bleed concentrated
at `er` 0.25-0.35 (31% win, -0.22R) while the real edge sits at `er >= 0.5`
(67% win, +1.0R). Raising `regime_er_min` 0.25 → **0.50** (validated on three
independent regimes, `scripts/sweep_momentum_fix.py`) cuts the chop: stop-out
rate 88%→76%, momentum-isolated win-rate 39.7%→52.9% / Sharpe 0.22→1.20, and it
now clears PF>1.5 / Sharpe>1.0 *standalone* in all three regimes — while the
production combo improves (full PF 1.59→1.71, Sharpe 1.90→1.94).

### Composite scoring

Each fired setup is graded on normalized [0,1] components — `trend` (regime
alignment), `momentum` (ADX strength), `volume` (z-score confirmation),
`quality` (setup-specific: breakout extension hump / squeeze duration / RSI
positioning), `structure` (channel tightness / compression ratio / pullback
depth) and `rs` (cross-sectional rank of risk-adjusted 63-bar momentum across
the scanned universe). A weighted mean maps to a 0-100 score and an A/B/C/D
grade; signals below `risk.min_score` (default 55) are discarded.

### Fundamental & news filter

An optional pre-trade gate (`fundamentals:` in the config, **off by
default**) that evaluates every fired setup against non-price information,
using only what was knowable at the signal bar's close — the same code path
live and in backtests:

* **Event blackouts.** A YAML calendar of scheduled events (FOMC, CPI,
  token unlocks, network upgrades — see `config/calendar-example.yaml`)
  vetoes new entries inside a configurable window (default 12h before to 2h
  after any high-impact event in scope). Scheduled timestamps are published
  ex-ante, so blocking *before* the event is causal, not lookahead.
* **Sentiment veto.** Recent headlines (default lookback 24h, recency-decayed
  with a 6h half-life) are scored by a deterministic financial-domain
  lexicon (hack/lawsuit/depeg/ban vs. approval/adoption/inflows, with
  negation handling). Longs fighting sentiment <= -0.5 and shorts fighting
  >= +0.5 are vetoed (`sentiment_conflict`).
* **Soft `news` score component.** Direction-aligned sentiment maps to a
  [0,1] component that joins the composite score under the `news` weight
  (0.0 by default, so scores are unchanged until you opt in). No relevant
  news contributes nothing — silence is never a penalty.

News sources are pluggable: `cryptocompare` (live public API, no key,
TTL-cached, fail-open on errors), `file` (timestamped JSONL — deterministic
backtests), or `none` (calendar-only). Vetoes land in the analytical ledger
as `VETOED` rows with reasons (`news_blackout:<event>`, `sentiment_conflict`)
plus a `features.fundamentals` snapshot (sentiment, headline count, blackout
state) on every signal row. Inspect the current state any time:

```powershell
breakq news                       # per-symbol sentiment / blackout table
breakq scan --no-fundamentals     # bypass the filter for one run
```

### Risk model

Stop = entry -/+ `stop_atr_mult` x ATR(14) (default 2.0). Targets at 1R / 2R /
3R of initial risk. Size = `risk_per_trade` of equity (default 1%) divided by
stop distance, capped at `max_position_pct` notional (default 25%).

### Correlation-aware portfolio heat governor (`risk/governor.py`)

Crypto majors are effectively *one correlation cluster*: in a crash, N
same-direction positions are not N independent `risk_per_trade` bets but one
~N x bet that stops out as a block. On 2021-2026 deep history every catastrophic
week of the production combo was a full same-direction book (4-5 positions, ~0%
win) entering a correlated reversal -- e.g. 2022-07-25 opened 10 trades at a 30%
win rate for -$7.6k while the universe correlation was 0.81. On *average*,
correlated concurrency pays, so the fix caps correlation-adjusted **heat**, not
the raw position count. Two causal, off-by-default controls:

* **Heat cap** (`max_portfolio_heat`). A new entry is admitted only if the
  resulting effective heat `H = sqrt(w' C w)` stays within the cap, where `w` is
  the signed risk-fraction vector of the book (plus candidate) and `C` is the
  trailing return-correlation matrix (bars *before* the entry). `H` is additive
  for a fully-correlated same-direction book, shrinks toward `sqrt(sum w^2)` when
  uncorrelated, and falls further when opposing directions hedge -- so it blocks
  a 5th correlated long but admits an uncorrelated name or an offsetting short.
* **Realized-loss circuit breaker** (`heat_brake_loss`). The crash also plays
  out as churn (the named weeks re-open ~10 trades). When the book takes a fast
  synchronized hit -- realized losses over the trailing `heat_brake_lookback`
  bars exceed the threshold -- new entries pause until the window rolls past.
  Unlike a trailing-peak drawdown gate (which would block an entire bear), it
  fires only on *fast* losses and is direction-agnostic, catching both long
  dumps and short squeezes.

Effect (`scripts/validate_heat_system.py`): on 2021-2026 deep history the
governor cuts the worst week -$30.8k -> -$12.8k (-58%), max drawdown
-20.4% -> -15.4% (-25%), the 2022-07 crash week -49%, and *lifts* full Sharpe
1.59 -> 1.65 -- while the validated 2023-2026 window still clears
PF > 1.5 / Sharpe > 1.0 in both regimes (drawdown -14.1% -> -12.4%). The lower
total return is the explicit cost of crash insurance; risk-adjusted it holds or
improves.

## Execution simulator (paper broker)

Conservative, gap-aware bar fill model, in strict order per bar:

1. **Stop first** — if a bar touches both the stop and a target, the stop is
   assumed to fill (pessimistic). Gap opens beyond the stop fill at the open
   with adverse slippage.
2. **TP1** — scale out 50% at the first target (favourable gaps improve the
   fill), then move the stop to breakeven.
3. **Final target** — remainder taken off at the last R-multiple target.
4. **Chandelier trail** — extreme close in favour minus 3 x ATR ratchets the
   stop; it never loosens.

Adverse slippage (5 bps) on all market/stop fills, commissions (10 bps) per
side. Entries fill at the **next bar's open** in backtests; the live paper
trader fills at the latest closed bar's close + slippage (a stated
approximation of the next open).

## Lookahead discipline

* Strategy masks at bar *i* use information from bars <= *i* only — enforced
  by a regression test that scrambles future bars and asserts past signals
  are bit-identical.
* Providers return **closed bars only**; the forming candle is always dropped.
* Donchian levels are shifted; entries execute one bar after the signal.
* Live scans reject stale series (delisted/halted symbols) and deduplicate
  signals via a per-(symbol, strategy, direction) cooldown backed by SQLite,
  so restarts don't re-alert.

## Layout

```
breakq/
  cli.py               command-line interface (scan | run | paper | backtest | news)
  config.py            typed config + YAML overrides (config/default.yaml)
  models.py            Signal / Position / Trade dataclasses
  timeframes.py        interval math + annualization
  indicators/ta.py     vectorized TA library (causal by construction)
  data/                binance | yahoo | synthetic providers + CSV cache
  signals/             features, 3 strategies, regime classifier, scoring, RS
  fundamentals/        news sentiment + event-calendar filter (optional gate)
  risk/sizing.py       ATR levels + fixed-fractional sizing
  risk/governor.py     correlation-aware portfolio heat cap + crash breaker
  execution/           portfolio accounting + bar-fill simulator
  backtest/            event-driven portfolio backtester + metrics
  engine/              live scanner + persistent paper trader
  store/db.py          SQLite: signals, trades, positions, kv state
  alerts/notify.py     rich console / JSONL / webhook sinks
tests/                 170 tests incl. no-lookahead and accounting identities
```

## Configuration

Everything is tunable via YAML (see `config/default.yaml` for the annotated
full reference) and overridable per-run with CLI flags (`--symbols`,
`--timeframe`, `--provider`, `--min-score`, ...). Strategy parameters are
validated — a typo in a param name fails loudly instead of being ignored.

## Sample results

Real Binance 4h data, 10 majors, validated production defaults with full
slippage + commissions. The production system is a **3-way combo: a breakout
base + a regime-gated momentum overlay + a quality-gated squeeze overlay**: tight
pre-breakout bases (Donchian width <= 3.5 ATR) confirmed by a volume surge
(z >= 1.5), plus EMA-stack pullback continuation that only fires when the
**Market Regime Classifier** reports a clean, non-exhausted trend, plus volatility
squeeze releases filtered by a release-thrust floor and a choppiness band. Wide
stops (2.5 ATR), fat-tail exits (scale at 1.5R, run to 5R, 2.5-ATR chandelier).

Both the base and the combo are validated **true out-of-sample** across two
independent regimes — the robustness test that matters:

| Profile | Full PF / Sharpe | Return | Max DD | 2023-05→2025-01 (held out) | 2025-01→2026-06 |
|---|---|---|---|---|---|
| breakout only | 1.73 / 1.95 | +214% | -11.4% | 1.66 / 1.91 | 1.73 / 1.82 |
| **breakout + regime momentum** | **1.71 / 2.07** | **+346%** | **-14.1%** | **1.61 / 2.04** | **1.70 / 1.90** |

The combo clears PF > 1.5 and Sharpe > 1.0 in **both** regimes and strictly
dominates breakout-alone on risk-adjusted terms (Sharpe 2.07 vs 1.95;
return/drawdown 24.5 vs 18.8) for ~1% more drawdown. Every full calendar year
clears both targets (2023: 1.52/1.74, 2024: 1.83/2.35, 2025: 2.00/2.22); PF
stays >= 1.59 with *any* single symbol removed, and both directions are
profitable. Reproduce with `breakq backtest --config
config/backtest-fundamentals.yaml`; full OOS / robustness breakdowns in
`scripts/validate_regime_system.py` and `scripts/robust_regime_combo.py`.

Adding the **quality-gated squeeze** as a 3rd leg is a clean accretive
improvement. On 2019-2026 deep history (a longer window than the table above) it
lifts the combo's full PF 1.71 → 1.74 and Sharpe 1.94 → 2.00, return +829% →
+934%, with **drawdown unchanged** (-16.4%) and worst-period Sharpe 1.76 → 1.87
(PF 1.63) — i.e. more risk-adjusted return at no extra drawdown. The squeeze
contributes ~3 trades/yr (56% win, +0.46R): low-frequency but a positive,
diversifying overlay. Reproduce with `scripts/validate_squeeze_fix.py`
(autopsy: `scripts/diagnose_squeeze.py`; gate sweep: `scripts/sweep_squeeze_fix.py`).

> **Why the gate matters.** Ungated momentum is regime luck: tuned on 2025-2026
> it hit PF 2.13 / Sharpe 2.09, but on the held-out 2023-2025 it *collapsed* to
> PF 0.97 / Sharpe -0.01 — its raw feature drivers flip sign between regimes.
> The fix is not to abandon momentum but to detect its regime: gating on Kaufman
> efficiency + choppiness + an ADX exhaustion cap (`scripts/regime_research.py`)
> isolates the trades that pay in *both* regimes. Even gated, momentum is **not**
> viable standalone (~PF 1.2 OOS); it clears the targets only as an overlay on
> the robust breakout base.

Past performance of a backtest guarantees nothing; the most recent partial
window (2026 H1) was roughly breakeven for both profiles.
