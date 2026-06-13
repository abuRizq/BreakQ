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

**3. `momentum` — EMA-stack pullback continuation.** Requires the trend stack
(EMA8 > EMA21 > EMA50, price above EMA200), ADX >= 20, a recent pullback that
tagged the EMA21 +- 0.5 ATR zone, RSI inside a healthy continuation band
(40-75 long), and a resumption trigger: close above the prior bar's high.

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
  signals/             features, 3 strategies, composite scoring, RS ranking
  fundamentals/        news sentiment + event-calendar filter (optional gate)
  risk/sizing.py       ATR levels + fixed-fractional sizing
  execution/           portfolio accounting + bar-fill simulator
  backtest/            event-driven portfolio backtester + metrics
  engine/              live scanner + persistent paper trader
  store/db.py          SQLite: signals, trades, positions, kv state
  alerts/notify.py     rich console / JSONL / webhook sinks
tests/                 34 tests incl. no-lookahead and accounting identities
```

## Configuration

Everything is tunable via YAML (see `config/default.yaml` for the annotated
full reference) and overridable per-run with CLI flags (`--symbols`,
`--timeframe`, `--provider`, `--min-score`, ...). Strategy parameters are
validated — a typo in a param name fails loudly instead of being ignored.

## Sample results

Real Binance 4h data, 10 majors, ~16 months (2025-01 to 2026-06), validated
production defaults with full slippage + commissions: **+61.7%** (Sharpe 1.82,
Sortino 2.12, win rate 55.8%, profit factor 1.73, max drawdown -11.4%, Calmar
3.69, 138 trades, avg hold 32 bars).

The edge is breakout-only, filtered to **tight pre-breakout bases** (Donchian
width <= 3.5 ATR) confirmed by a **volume surge** (z >= 1.5), with wide stops
(2.5 ATR) and fat-tail exits (scale at 1.5R, run to 5R, 2.5-ATR chandelier).
It was selected on *worst-case* robustness, not peak backtest PF: it clears
PF > 1.5 / Sharpe > 1.0 in every time sub-period (held-out second half: PF
1.42, Sharpe 1.13), stays above PF 1.55 with the single best symbol removed,
and is profitable on both long and short sides and 8 of 10 symbols. Reproduce
with `breakq backtest --config config/backtest-fundamentals.yaml`.

Past performance of a backtest guarantees nothing; the period includes a
broadly favourable crypto regime and the short side benefited from it.
