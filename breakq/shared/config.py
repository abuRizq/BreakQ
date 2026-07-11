"""Configuration: typed defaults and the pure deep-merge helper.

This module is the source of truth for all engine defaults.  It imports only
the stdlib + ``dataclasses`` — the YAML file load lives in
``breakq.infrastructure.config_loader`` (the IO boundary).
"""
from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

DEFAULT_SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "ADAUSDT", "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT",
]

DEFAULT_STRATEGIES = {
    "breakout": {"enabled": True},
}

DEFAULT_SCORE_WEIGHTS = {
    "trend": 0.22,
    "velocity": 0.18,
    "volume": 0.18,
    "quality": 0.18,
    "structure": 0.14,
    "rs": 0.10,
    "news": 0.0,    # sentiment component; >0 only matters with fundamentals enabled
}


@dataclass
class AutoWithdrawConfig:
    """Auto-Sweep / Profit Harvesting: physically withdraw profits above a base.

    When enabled, after every trade close any portfolio equity above
    ``base_capital`` is **physically deducted** from cash (a real
    withdrawal), so the equity curve reflects the depleted balance and
    position sizing naturally caps itself.  The harvested total is tracked
    as secured income (``total_withdrawn`` in the metrics).

    Disabled by default.  When ``base_capital`` is 0 and enabled, it falls
    back to the backtest's ``initial_equity`` (or the paper trader's
    starting cash) as the base.
    """
    enabled: bool = False
    base_capital: float = 0.0  # 0 = use initial_equity as the base


@dataclass
class DailyBrakeConfig:
    """FTMO-style mechanical loss guard (off by default).

    A live-trading hard backstop that *flattens the book and halts new entries*
    before a prop-firm loss line is touched.  Two independent triggers, both
    evaluated on each marked bar using only that bar's equity (no future bars,
    so the no-lookahead invariant holds; the brake is friction on the realized
    path, exactly like a protective stop):

      * intraday DAILY brake (``daily_halt_loss``): when equity falls this
        fraction below the current UTC day's opening equity, flatten the book
        and stop opening new positions until the next UTC day.  Set it strictly
        BELOW the real daily-loss limit so one further bar's slippage cannot
        push the realized day-loss past the limit.
      * soft DAILY ENTRY cutoff (``daily_entry_halt_loss``): when equity falls
        this fraction below the day-open equity, stop opening NEW positions for
        the rest of the UTC day WITHOUT flattening -- existing positions keep
        their stops/targets/trail.  Set it below ``daily_halt_loss`` to break
        the classic breach anatomy (a stop-out cluster followed by same-day
        re-entries that get stopped into a second cluster) while letting the
        surviving book finish its day.  0 = off.
      * static FLOOR (``static_floor_loss``): when equity falls this fraction
        below the static ``initial_balance`` (0 => ``backtest.initial_equity``),
        flatten and halt for the *rest of the run* -- a permanent kill-switch.
        Mirrors FTMO's static max-loss line, which does NOT trail the high.

    On a compounding backtest the static floor never fires (equity only grows
    above the initial balance) and the daily brake fires only on a genuine
    multi-bar bleed day, so enabling this on a well-sized book leaves the
    validated metrics essentially unchanged -- it is a tail backstop, not a
    return lever.  The PRIMARY loss control is still position sizing (the heat
    cap bounds the worst single-bar correlated loss; full-history max-drawdown
    upper-bounds loss-from-initial).  The decision logic lives in the shared
    ``domain.risk.LossGuard``, driven identically by the backtest engine AND the
    live paper trader, so a funded account gets the protection the book is
    validated against (a permanent static-floor stop persists across restarts).
    """
    enabled: bool = False
    initial_balance: float = 0.0   # 0 = use backtest.initial_equity as the static base
    daily_halt_loss: float = 0.0   # 0 = off; flatten + halt for the UTC day at this intraday loss vs day-open equity
    daily_entry_halt_loss: float = 0.0  # 0 = off; block NEW entries (no flatten) for the UTC day at this loss vs day-open
    static_floor_loss: float = 0.0  # 0 = off; flatten + permanently stop at this loss vs initial_balance
    # ── responsive floor throttle: de-risk PROGRESSIVELY as loss-from-initial
    #    approaches the floor, instead of the blunt static-floor kill.  Scales
    #    BOTH per-trade size AND the heat cap by a factor that ramps from 1.0 at
    #    ``throttle_start_loss`` down to ``throttle_min_scale`` at
    #    ``throttle_floor_loss`` (linear in loss-from-initial), so a fresh account
    #    starting at the worst point bleeds ever-smaller bets — it asymptotically
    #    approaches but cannot reach the floor, and stays alive to recover (the
    #    static_floor above remains the hard last-resort backstop, now reachable
    #    only with tiny throttled positions so its overshoot is small).  Keyed on
    #    current equity vs the static base => causal / no-lookahead.  Off by default.
    throttle_enabled: bool = False
    throttle_start_loss: float = 0.0   # begin throttling once loss-from-initial exceeds this fraction
    throttle_floor_loss: float = 0.0   # size multiplier reaches throttle_min_scale at this loss-from-initial
    throttle_min_scale: float = 0.0    # floor on the size multiplier at/below throttle_floor_loss


@dataclass
class EquityScalingConfig:
    """Cushion-based risk scaling for STATIC-floor prop accounts (off by default).

    FTMO's 2-Step Maximum Loss is a fixed dollar floor off the INITIAL balance,
    so banked profit is genuine, exploitable risk capacity — the upside mirror
    of the daily-brake's responsive floor throttle (a CPPI structure: the risk
    budget grows with the cushion above the floor).  Two geometric facts bound
    it, both measured in the 2026-07 portfolio campaign:

      * The ramp may only begin once the cushion covers the AMPLIFIED
        worst-start excursion (scale up at a peak and the next drawdown arrives
        at full size), so ``ramp_start_gain`` belongs at/above the book's
        measured worst-start loss-from-initial.
      * The daily 5% line is ALSO fixed dollars of initial — it does not grow
        with equity — so past the ramp the multiplier DECAYS as
        ``max_scale * base / equity``: dollar risk per trade is capped forever
        at ``max_scale`` x the base dial, and risk as a fraction of a growing
        account falls.  Size ``max_scale`` so the worst backtested day's
        dollars stay inside the daily line's dollars.

    When enabled, the LossGuard's daily-brake thresholds become DOLLAR-ANCHORED
    (fractions of min(day-open, initial) instead of day-open), because a
    fraction-of-day-open halt drifts past the venue's fixed-dollar daily line
    once equity runs above ~1/(1-f) of initial.  The multiplier rides the same
    seam as the floor throttle — per-trade size AND the governor heat cap
    together (scaling size alone is inert when the heat cap binds).  Causal:
    keyed on current equity vs the static base only.
    """
    enabled: bool = False
    ramp_start_gain: float = 0.10   # cushion (gain-from-initial) where the ramp begins
    ramp_full_gain: float = 0.20    # cushion where the ramp reaches max_scale
    max_scale: float = 1.8          # dollar-risk ceiling as a multiple of the base dial


@dataclass
class RiskConfig:
    stop_atr_mult: float = 2.0          # initial stop distance in ATRs
    target_r_multiples: tuple = (1.0, 2.0, 3.0)
    risk_per_trade: float = 0.01        # fraction of equity risked per trade
    max_position_pct: float = 0.25      # max notional as fraction of equity
    max_open_positions: int = 5
    qty_step: float = 0.0               # round qty down to this step (0 = no rounding)
    min_score: float = 55.0             # minimum composite score to act on
    allow_short: bool = True
    # ── correlation-aware portfolio heat governor (off by default) ──
    # Caps effective heat H = sqrt(w' C w): the correlation-adjusted sum of open
    # risk.  Blocks a new entry that would push correlated same-direction heat
    # over the cap (the mechanism behind correlation-crash blow-ups).  See
    # breakq/risk/governor.py.  0 = disabled (raw max_open_positions only).
    max_portfolio_heat: float = 0.0     # cap on sqrt(w'Cw) as a fraction of equity
    corr_lookback: int = 30             # trailing bars for the entry-time correlation matrix
    corr_floor: float = 0.0             # floor off-diagonal correlations (conservative); 0 = raw
    # Rolling-window realized-loss circuit breaker: pause NEW entries when the
    # book takes a fast synchronized hit (a correlation crash materializing).
    heat_brake_loss: float = 0.0        # 0 = off; pause entries when trailing realized loss > this fraction of equity
    heat_brake_lookback: int = 42       # trailing bars for the realized-loss window (~1 week on 4h)
    # ── auto-withdraw / profit harvesting (off by default) ──
    auto_withdraw: AutoWithdrawConfig = field(default_factory=AutoWithdrawConfig)
    # ── FTMO-style mechanical loss guard (off by default) ──
    daily_brake: DailyBrakeConfig = field(default_factory=DailyBrakeConfig)
    # ── cushion-based risk scaling for static-floor prop accounts (off by default) ──
    equity_scaling: EquityScalingConfig = field(default_factory=EquityScalingConfig)
    # ── per-strategy risk multipliers (empty = every leg at full dial) ──
    # {strategy_name: multiplier} applied on top of risk_per_trade for that
    # leg's entries — the mechanism behind per-leg risk caps in a multi-leg
    # book (e.g. a WARN-admitted leg capped to a slice of the daily budget).
    # Scales BOTH the position size and the governor heat contribution.
    strategy_risk_scale: dict = field(default_factory=dict)


# ── TCA: Transaction Cost Analysis (Almgren-Chriss market-impact model) ──────
# An institutional execution model that replaces the naive static-slippage fill
# with a concave (square-root law) market-impact estimate, hard participation
# ceilings (capacity-aware partial fills, not runaway slippage), and asymmetric
# maker/taker costs.  OFF by default: when ``enabled`` is false the simulator
# keeps its legacy static-bps behaviour bit-for-bit (so the validated production
# results and the no-lookahead tests are unchanged).  See breakq/execution/tca.py.
@dataclass
class TCAConfig:
    enabled: bool = False               # engage the dynamic TCA model (else static slippage)
    # ── Pillar 1: square-root law of market impact ──
    gamma_constant: float = 0.2         # empirical impact coefficient (tuning knob)
    vol_ratio_cap: float = 3.0          # clip current_ATR/median_ATR here (news-spike guard)
    # Absolute order size = position notional * (simulated_capital / backtest equity).
    # 0 => no AUM upscaling: use the backtest's own notional (a tiny book has ~no
    # impact, which is correct).  Set this to a realistic institutional AUM to
    # stress capacity regardless of the backtest's nominal initial_equity.
    simulated_capital: float = 0.0
    # ── Pillar 2: participation-rate ceiling ──
    max_participation_rate: float = 0.10  # cap order as a fraction of the bar's traded notional
    # ── Pillar 3: asymmetric maker/taker + capped gaps ──
    maker_spread_bps: float = 1.0       # baseline limit/take-profit (maker) cost
    taker_spread_bps: float = 5.0       # baseline stop/market (taker) spread, added to impact
    gap_multiplier: float = 2.0         # fixed (NOT exponential) penalty when a gap blows a stop


# ── Futures / Margin model (perpetual-swap simulator) ────────────────────────
# The institutional execution model for a USD-margined perpetual-futures account.
# When ``enabled`` the engine stops behaving like the inconsistent spot hybrid
# (cash-constrained longs but free, marginless shorts) and instead simulates a
# real cross-margin futures book:
#   * BOTH legs are sized symmetrically against *available margin* (initial
#     margin = notional / leverage), so a short can no longer mint unbounded
#     free notional, and short proceeds can no longer secretly fund longs;
#   * positions accrue periodic **funding** (longs pay shorts when the funding
#     rate is positive, mirrored when negative) every ``funding_interval_hours``;
#   * a position that breaches its **maintenance margin** is **liquidated** at a
#     mark-price-derived liquidation level (with a liquidation penalty), which
#     correctly bounds a loss at ~the posted margin rather than letting a short
#     run unbounded.
# OFF by default: when ``enabled`` is false the simulator keeps its legacy
# spot-style behaviour bit-for-bit (so the spot-validated configs and the full
# test suite are unchanged).  See breakq/domain/execution/portfolio.py +
# simulator.py.  The matching authentic data feed is the ``binance_futures``
# provider (fapi USD-M klines).
@dataclass
class FuturesConfig:
    enabled: bool = False               # engage the futures/margin model (else legacy spot path)
    leverage: float = 3.0               # account leverage: initial margin = notional / leverage
    maintenance_margin_rate: float = 0.005  # MMR: maintenance margin = notional * mmr (0.5%)
    # Perpetual funding.  Per-interval rate charged on the position's mark
    # notional; a positive rate means longs pay shorts (the typical contango
    # carry).  Default 0.0 => no funding (neutral) so legacy results reproduce;
    # set to a realistic constant (Binance baseline ~0.0001 / 8h ≈ 11%/yr) or a
    # measured average for a true perpetual carry.
    funding_rate: float = 0.0
    funding_interval_hours: float = 8.0  # funding charged every N hours (Binance USD-M = 8h)
    liquidation_fee_rate: float = 0.0125  # extra taker penalty on a forced liquidation (1.25%)
    # CFD venue swap (overnight financing).  Annual percent of the position's
    # mark notional in the MT5 sign convention (NEGATIVE = the trader pays;
    # FTMO crypto CFDs quote about -30 on BOTH sides, i.e. ~8.3 bps per day
    # held).  Unlike perpetual funding this is symmetric — longs AND shorts
    # pay — so it cannot be approximated with ``funding_rate``.  Settled once
    # per whole 24h the position is held, folded into the trade's net PnL like
    # funding (the ledger/trades "funding" column carries both).  0.0 = off,
    # preserving every validated result byte-for-byte.
    swap_annual_pct: float = 0.0


@dataclass
class ExecutionConfig:
    slippage_bps: float = 5.0           # adverse slippage on market/stop fills
    commission_bps: float = 10.0        # per-side commission (taker)
    tp1_fraction: float = 0.5           # fraction scaled out at first target
    breakeven_after_tp1: bool = True
    trail_atr_mult: float = 3.0         # chandelier trail distance in ATRs
    trail_from_entry: bool = False      # trail immediately vs. only after TP1
    exit_at_final_target: bool = True   # take remainder off at last R target
    tca: TCAConfig = field(default_factory=TCAConfig)
    futures: FuturesConfig = field(default_factory=FuturesConfig)


@dataclass
class LiveConfig:
    """Live (real-capital) trading control plane.

    Engaged only by ``breakq live`` and **off + safe by default**: a fresh config
    runs in ``dry_run`` against a deterministic in-memory exchange (no order ever
    leaves the machine), on ``testnet`` if it ever does, and refuses to touch a
    real-capital venue unless BOTH ``dry_run=false`` and ``confirm_live=true`` are
    set *and* the operator passes the CLI's explicit live confirmation.  Credentials
    are read from the environment by name — never stored in a YAML file.

    Beyond the venue plumbing this owns the *operational* guardrails that protect
    real money: gross-exposure and per-position notional caps applied *before* an
    order is sent, a file-based kill switch that flattens and halts, and a
    consecutive-error circuit breaker.  The strategy-level FTMO loss lines remain
    ``risk.daily_brake`` (the shared ``LossGuard``), now driven off the broker's
    real account equity.
    """
    enabled: bool = False
    # ── venue ──
    broker: str = "binance_futures"
    testnet: bool = True
    dry_run: bool = True               # route orders to the in-memory exchange
    confirm_live: bool = False         # must be true (with --confirm-live) for real capital
    broker_api_key_env: str = "BREAKQ_BINANCE_KEY"      # env var holding the API key
    broker_api_secret_env: str = "BREAKQ_BINANCE_SECRET"
    quote_asset: str = "USDT"
    leverage: int = 3                  # account leverage set per symbol on start
    recv_window: int = 5000
    # ── MetaTrader 5 venue (FTMO and any MT5 broker) ──
    # The password is read from broker_api_secret_env (never stored here); leave
    # login/server/path empty to attach to whatever account the running MT5
    # terminal is already logged into (the simplest FTMO setup).
    mt5_login: int = 0                 # MT5 account number (0 => use logged-in terminal)
    mt5_server: str = ""               # MT5 server name, e.g. "FTMO-Demo" / "FTMO-Server"
    mt5_terminal_path: str = ""        # path to terminal64.exe (blank => auto-detect)
    mt5_magic: int = 990905            # EA magic number stamped on this engine's orders
    mt5_deviation_points: int = 20     # max market-order slippage tolerance in points
    # Best-execution: a market order that the server REQUOTES / reports a moved
    # price did NOT trade, so we may safely re-capture the freshest best bid/ask
    # and resubmit within the deviation guard rather than dropping the fill.  Only
    # the price-rejection retcode family is retried (no double-fill risk); a
    # timeout/connection error is never retried in-loop (a fill may have landed).
    mt5_max_requotes: int = 3          # extra resubmits chasing the live quote (0 => single shot)
    mt5_requote_backoff_ms: int = 50   # pause between requote retries so a fresh tick arrives
    request_timeout: float = 10.0
    max_retries: int = 3
    weight_limit: int = 2400
    dry_run_equity: float = 10_000.0   # starting equity for the dry-run FakeBroker
    # ── lifecycle / cycle cadence ──
    poll_seconds: int = 0              # legacy fixed-poll interval (0 => scan.poll_seconds); only used when bar alignment is off (scan.align_to_bar / --poll)
    # Management-only cycles between bar closes (bar-aligned mode): no scan, no
    # entries — just the risk truth that moves tick-by-tick (kill switch,
    # venue-fill reconciliation, naked-stop re-arm, the loss guard on REAL
    # account equity).  Signals still fire once per closed bar.  0 => off.
    manage_poll_seconds: int = 60
    # Refuse to ENTER on a signal whose bar closed more than this fraction of a
    # bar ago (0 => off).  A healthy aligned loop enters seconds after the
    # close — the live twin of the backtest's next-open fill; a restart hours
    # into a bar must not market-chase a breakout that has already run.
    max_signal_age_bars: float = 0.75
    reconcile_on_start: bool = True    # adopt/clean exchange state before the first cycle
    trail_enabled: bool = True         # ratchet the server-side stop (chandelier)
    protect_orphans: bool = True       # arm a protective stop on an untracked live position
    # ── operational risk guardrails (pre-trade, in addition to the strategy risk) ──
    max_open_positions: int = 0        # 0 => use risk.max_open_positions
    max_position_notional: float = 0.0 # absolute cap per new position (0 => risk.max_position_pct)
    max_gross_exposure: float = 0.0    # cap Σ|notional| / equity across the book (0 => off)
    min_free_margin_frac: float = 0.05 # refuse new entries below this fraction of equity free
    max_consecutive_errors: int = 5    # halt after this many back-to-back cycle failures
    kill_switch_file: str = ""         # if this path exists: flatten everything and halt
    # ── analyst journal (narrative intelligence) ──
    # When on, the session log carries the desk's full written reasoning each
    # cycle — per-symbol gate-by-gate rejection analysis, score/sizing/loss-line
    # arithmetic — instead of one dry summary line.  Pure observability: it
    # never alters a trading decision.
    narration: bool = True


@dataclass
class ScanConfig:
    provider: str = "binance"
    symbols: list = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    # Hybrid signal-feed: present the provider's data under the EXECUTION
    # venue's tickers ({venue_symbol: feed_symbol}, e.g. BTCUSD: BTCUSDT to
    # signal on binance klines while orders route to FTMO/MT5).  `symbols`
    # then lists venue tickers; an unmapped symbol passes through unchanged.
    # Empty (the default) = identity, byte-for-byte legacy.
    symbol_map: dict = field(default_factory=dict)
    timeframe: str = "4h"
    lookback_bars: int = 420            # bars fetched per scan (>=210 for trend filter)
    poll_seconds: int = 300             # legacy fixed-poll interval; only used when align_to_bar is off (or --poll is passed)
    cooldown_bars: int = 12             # min bars between repeat signals per (sym, strat, dir)
    # ── candle-clock cadence ──
    # Signals exist only on CLOSED bars, so the loops schedule full scans on the
    # bar-close boundary (+grace) instead of blind fixed polling: a new candle
    # is evaluated seconds after it closes (not up to poll_seconds late) and the
    # same closed bar is never redundantly re-scanned ~47x per 4h bar.  Bar
    # boundaries follow the provider's clock (see DataProvider.clock_offset_s).
    align_to_bar: bool = True           # scan on bar closes; false => legacy fixed polling
    bar_close_grace_s: float = 10.0     # wait after the close for the venue to publish the candle
    # In-cycle bar synchronization: after a close, symbols whose new bar hasn't
    # been published yet are re-fetched (retries x backoff) so the whole
    # cross-section — and its relative-strength ranking — evaluates one bar.
    bar_sync_retries: int = 5           # re-fetch attempts for laggard symbols
    bar_sync_backoff_s: float = 3.0     # pause between laggard re-fetches
    # MT5 lazily back-fills a symbol's history, so the first fetch can return a
    # short window and starve the indicator warm-up. The mt5 provider re-polls up
    # to this many times (pausing history_sync_backoff_s between attempts) so the
    # full warm-up window is present on the FIRST scan — the bot fires from its
    # first candle instead of waiting ~35 days (on 4h) for bars to accumulate live.
    history_sync_attempts: int = 8      # (mt5 only) history back-fill re-poll budget
    history_sync_backoff_s: float = 0.75  # (mt5 only) pause between back-fill re-polls


@dataclass
class BacktestConfig:
    initial_equity: float = 100_000.0
    bars: int = 3000
    warmup_bars: int = 210              # bars skipped before signals are eligible
    start_date: str | None = None       # YYYY-MM-DD; if set, slice data from this date
    end_date: str | None = None         # YYYY-MM-DD inclusive; if set, slice data up to this date


@dataclass
class PathsConfig:
    db_path: str = "data/breakq.db"
    # ── Separation of Consumption Concerns (see breakq/artifacts) ──
    # Each backtest run is a self-contained workspace under runs/<run_id>/ with
    # machine/ (ML), agent/ (LLM) and human/ (PM) tiers.  Continuous live modes
    # (scan/run/paper) stream into sessions/ instead — they have no discrete run.
    runs_dir: str = "runs"
    sessions_dir: str = "sessions"
    jsonl_path: str = "sessions/signals.jsonl"   # live-alert sink
    cache_dir: str = ".cache"
    # Legacy flat dump.  Production no longer writes here; retained only so the
    # analyzer can still *read* pre-overhaul artifacts via a fallback path.
    output_dir: str = "output"


@dataclass
class AlertsConfig:
    console: bool = True
    jsonl: bool = True
    webhook_url: str = ""               # optional: Discord/Slack-compatible JSON POST


@dataclass
class LedgerConfig:
    enabled: bool = True
    # Live modes (scan/run/paper) append to a per-day session ledger.  Backtests
    # ignore this template entirely: their ledger is owned by the run workspace
    # and written per-run to runs/<run_id>/machine/ledger.jsonl (no more per-day
    # aggregation across unrelated runs).
    path_template: str = "sessions/{mode}/ledger_{date}.jsonl"
    buffer_size: int = 100
    include_vetoed: bool = True     # log vetoed signals (score < min_score)
    include_stale: bool = False     # log stale signals (ATR invalid / warmup)
    compress_on_close: bool = False # gzip the file when the writer closes


@dataclass
class FundamentalsConfig:
    """Fundamental & news filter: event blackout windows + news sentiment.

    Disabled by default so existing configs and backtests are unchanged.
    """
    enabled: bool = False
    news_provider: str = "cryptocompare"  # cryptocompare | file | none
    news_file: str = ""                   # JSONL headlines (required for 'file')
    calendar_file: str = ""               # YAML scheduled-event calendar (optional)
    sentiment_veto: float = 0.5           # veto conflicting signals at |sentiment| >= this (0 = off)
    sentiment_lookback_hours: float = 24.0
    sentiment_half_life_hours: float = 6.0  # recency decay of headline weight
    blackout_pre_hours: float = 12.0      # no new entries this long before an event
    blackout_post_hours: float = 2.0      # ... and this long after it
    min_impact: str = "high"              # blackout applies to events >= this impact
    cache_ttl_seconds: int = 300          # live news API cache per asset


# ── Validation Stack v2: the unified institutional validation system ────────
# The greenfield successor to QSIM / MOFP / WFO-CV / Robustness (2026-07-10):
# ONE system (`breakq validate`, breakq/application/validation/) that runs eight
# evidence suites over the production Backtester — significance (PSR/DSR with
# HAC-adjusted standard errors + minTRL), temporal (purged+embargoed walk-forward
# with paired fold statistics + regime breakdown), overfit (canonical CPCV,
# Monte-Carlo permutation tests, random-entry nulls; PBO/Reality-Check/SPA in
# grid mode), parameter (Sobol plateau analysis), asset (leave-k-out + HHI),
# execution (friction multiplier stress + TCA capacity), data (noise / gap
# stress) and fitness (holistic health + kill-switches) — and folds them into a
# single deterministic verdict (CERTIFIED / APPROVED / PROVISIONAL / REJECTED /
# VETOED / INCONCLUSIVE).  Every threshold lives here (single source of truth;
# `--set validation.x.y=v` overrides any of them).  Budgets are per-level
# (`quick` / `standard` / `deep`) and change SAMPLE COUNTS only, never the
# statistical bases, so levels stay comparable.
@dataclass
class ValidationExecutionConfig:
    """Parallel-execution settings for the validation kernel."""
    n_jobs: int = 0            # 0 = auto (min(cpu_count - 1, 8)); 1 = serial
    backend: str = "auto"      # auto | loky | process | serial
    cache: bool = True         # memoize identical evaluations within one run


@dataclass
class ValidationBudgetConfig:
    """Sampling budget for one effort level.  Budgets scale evidence volume
    (folds / permutations / samples), never the statistical method itself."""
    wf_folds: int = 8          # temporal walk-forward folds (cost: 2 backtests each)
    cpcv_blocks: int = 12      # CPCV block count N (cost: N backtests; paths are free)
    permutations: int = 200    # Masters permuted-data re-runs (0 = skip the gate)
    random_entry: int = 100    # random-entry null re-runs (0 = skip the gate)
    param_samples: int = 64    # Sobol samples over the tuned-parameter box
    param_grid_2d: int = 0     # response-surface pairs rendered (deep level only)
    bootstrap: int = 2000      # stationary-bootstrap resamples (CIs, RC/SPA)
    cscv_splits: int = 12      # CSCV partition count for PBO (grid mode)
    noise_seeds: int = 8       # OHLC noise-infusion re-runs
    drop_seeds: int = 3        # random bar-drop re-runs
    outage_runs: int = 1       # single-symbol outage re-runs
    capacity_points: int = 2   # TCA capacity-curve points evaluated
    leave_two_out: int = 0     # random leave-2-out asset re-runs (deep level)


def _budget_quick() -> ValidationBudgetConfig:
    return ValidationBudgetConfig(
        wf_folds=4, cpcv_blocks=8, permutations=0, random_entry=0,
        param_samples=16, param_grid_2d=0, bootstrap=500, cscv_splits=8,
        noise_seeds=0, drop_seeds=0, outage_runs=0, capacity_points=0,
        leave_two_out=0,
    )


def _budget_standard() -> ValidationBudgetConfig:
    return ValidationBudgetConfig()


def _budget_deep() -> ValidationBudgetConfig:
    return ValidationBudgetConfig(
        wf_folds=12, cpcv_blocks=16, permutations=1000, random_entry=400,
        param_samples=128, param_grid_2d=2, bootstrap=5000, cscv_splits=16,
        noise_seeds=12, drop_seeds=6, outage_runs=2, capacity_points=6,
        leave_two_out=10,
    )


@dataclass
class ValidationSignificanceConfig:
    """Suite 1 — is the edge statistically distinguishable from noise?

    PSR/DSR are computed on per-bar equity log-returns (ddof=1 throughout);
    the HAC (Lo 2002) autocorrelation-adjusted variant is the one that gates.
    DSR's trial count is wired to the REAL search breadth: the max of
    `n_trials`, the optimizer ledger's distinct-trial count and the grid size.
    """
    enabled: bool = True
    min_trades: int = 30           # below this the suite is INCONCLUSIVE, not judged
    alpha: float = 0.05            # significance level for trade-level tests
    sr_benchmark: float = 0.0      # PSR benchmark Sharpe (per-bar units)
    psr_pass: float = 0.95         # HAC-adjusted PSR floor for PASS
    psr_warn: float = 0.90         # ... for WARN (below => FAIL)
    dsr_pass: float = 0.50         # DSR floor for PASS
    dsr_warn: float = 0.30         # ... for WARN (below => FAIL)
    hac: bool = True               # gate on the HAC-adjusted PSR/DSR (raw also reported)
    n_trials: int = 0              # declared search breadth (0 => auto from ledger/grid)


@dataclass
class ValidationTemporalConfig:
    """Suite 2 — does the edge generalize forward through unseen time?

    Purged + embargoed walk-forward: the seam between train and OOS is purged by
    (warmup + the baseline's observed max holding period) bars and embargoed on
    BOTH edges, so no label or indicator state leaks across.  Fold evidence is
    judged with paired statistics (Wilcoxon on per-fold IS vs OOS), not a ratio
    of means.
    """
    enabled: bool = True
    train_months: float = 24.0
    test_months: float = 6.0
    step_months: float = 6.0
    scheme: str = "rolling"        # rolling (fixed train) | anchored (expanding train)
    metric: str = "sharpe"
    purge_bars: int = 0            # 0 => warmup + observed max holding period
    embargo_frac: float = 0.01    # embargo as fraction of the OOS window bars
    min_oos_trades: int = 5        # folds with fewer OOS trades are non-evaluable
    min_usable_folds: int = 4      # fewer usable folds => INCONCLUSIVE gate
    oos_sharpe_floor: float = 0.0  # mean OOS Sharpe below this => FAIL (collapse)
    min_positive_fraction: float = 0.60  # >= this share of OOS folds net-positive
    paired_alpha: float = 0.05     # Wilcoxon significance for IS->OOS degradation
    paired_delta_warn: float = -0.5  # WARN when significant AND median Sharpe delta below this
    regime_min_share: float = 0.25   # regimes covering >= this share of history are gated
    regime_warn_sharpe: float = 0.0  # WARN if OOS Sharpe in a major regime is below this


@dataclass
class ValidationOverfitConfig:
    """Suite 3 — is the result selection bias or path luck?

    Canonical CPCV (purged+embargoed blocks, paths = C(N, k) combinations
    WITHOUT replacement), Monte-Carlo permutation tests (Masters), and a
    random-entry null.  In grid mode the suite additionally computes CSCV-PBO
    and White's Reality Check / Hansen's SPA across the candidate population.
    """
    enabled: bool = True
    test_groups: int = 4           # k blocks per CPCV path => C(N, k) paths
    max_paths: int = 5000          # hard cap on enumerated paths
    embargo_frac: float = 0.01     # guard band trimmed at each interior block seam
    min_profitable_fraction: float = 0.60  # share of paths net-positive
    min_median_sharpe: float = 0.30        # median path Sharpe floor
    ruin_dd: float = 0.40          # 5th-percentile path MaxDD worse than this => FAIL
    perm_alpha_pass: float = 0.05  # permutation p-value PASS ceiling
    perm_alpha_warn: float = 0.10  # ... WARN ceiling (above => FAIL)
    null_quantile: float = 0.95    # observed expectancy must beat this null quantile
    pbo_warn: float = 0.20         # PBO above this => WARN (grid mode)
    pbo_fail: float = 0.50         # PBO above this => FAIL (grid mode)
    spa_alpha: float = 0.05        # Reality Check / SPA p-value gate (grid mode)


@dataclass
class ValidationParameterConfig:
    """Suite 4 — does the edge sit on a parameter plateau or a lucky needle?

    Sobol (quasi-Monte-Carlo) sampling over a relative box around each
    explicitly-tuned parameter; integer parameters are sampled on the integer
    lattice of the box and deduplicated (a parameter whose box contains no
    second integer is excluded and reported, never silently un-perturbed).
    """
    enabled: bool = True
    box_rel: float = 0.20          # +/- relative half-width of the sampling box
    metric: str = "sharpe"
    profitable_fraction_floor: float = 0.70  # share of samples that stay profitable
    plateau_floor: float = 0.60    # neighborhood-mean(metric) / baseline floor
    max_robust_cv: float = 0.60    # robust (MAD-based) dispersion cap
    profit_sharpe_floor: float = 0.0   # a sample is "profitable" if sharpe > this ...
    profit_pf_floor: float = 1.0       # ... and profit_factor > this
    grid_points_1d: int = 5        # per-parameter 1-D response-curve points
    top_pairs_2d: int = 2          # most-sensitive pairs surfaced as 2-D grids (deep)
    params: list = field(default_factory=list)  # [] = auto: explicitly-set numeric params
    # Values that mean "feature off" for some strategy params — excluded from
    # the perturbation surface (was a hardcoded tuple in the old stack).
    off_sentinels: tuple = (99.0, 999.0, 1000.0, 1.01, 200.0)


@dataclass
class ValidationAssetConfig:
    """Suite 5 — is the edge one lucky market?  Leave-k-out + concentration."""
    enabled: bool = True
    max_pnl_share: float = 0.50    # max share of positive PnL any single asset may own
    hhi_warn: float = 0.30         # Herfindahl of positive-PnL shares: WARN above
    hhi_fail: float = 0.50         # ... FAIL above
    min_remaining_pf: float = 1.0  # dropping any asset must leave PF >= this
    require_profitable_without_any: bool = True
    leave_k: int = 2               # k for the deep-level leave-k-out re-runs


@dataclass
class ValidationExecStressConfig:
    """Suite 6 — does the edge survive real-world frictions and size?"""
    enabled: bool = True
    friction_multipliers: tuple = (1.5, 2.0, 3.0)  # slippage/spread/fee multipliers re-run
    survive_multiplier: float = 2.0   # PASS requires net-positive at this multiplier
    # TCA capacity curve: simulated_capital points (only meaningful when
    # execution.tca is enabled; skipped otherwise).
    capacity_grid: tuple = (100_000.0, 1_000_000.0, 10_000_000.0)


@dataclass
class ValidationDataStressConfig:
    """Suite 7 — does the edge survive imperfect data?"""
    enabled: bool = True
    noise_frac: float = 0.25       # OHLC jitter amplitude as fraction of each bar's true range
    drop_frac: float = 0.005       # share of bars randomly dropped per seed
    outage_frac: float = 0.20      # contiguous gap length (fraction of history) for one symbol
    min_sharpe_retention_pass: float = 0.50  # median stressed Sharpe / baseline floor
    min_sharpe_retention_warn: float = 0.25  # ... WARN floor (below => FAIL)


@dataclass
class ValidationFitnessWeightsConfig:
    """Fitness-suite category weights (renormalized)."""
    growth: float = 0.35
    capital_protection: float = 0.35
    operational_health: float = 0.30


@dataclass
class ValidationFitnessNormalizationConfig:
    """Saturating ramps mapping raw metrics onto [0, 1] sub-scores."""
    cagr_floor: float = 0.0
    cagr_target: float = 0.50
    pf_floor: float = 1.0
    pf_target: float = 2.0
    w_cagr: float = 0.5
    w_pf: float = 0.5
    max_dd_good: float = 0.0
    max_dd_bad: float = 0.30
    dd_duration_good_frac: float = 0.0
    dd_duration_bad_frac: float = 0.50
    w_max_dd: float = 0.6
    w_dd_duration: float = 0.4
    win_rate_floor: float = 0.30
    win_rate_target: float = 0.60
    avg_r_floor: float = 0.0
    avg_r_target: float = 0.50
    trade_freq_floor: float = 4.0
    trade_freq_target: float = 24.0
    trade_freq_hyper: float = 1500.0
    w_win_rate: float = 0.34
    w_avg_r: float = 0.33
    w_trade_freq: float = 0.33


@dataclass
class ValidationKillSwitchConfig:
    """Absolute operational floors.  Any trip => the FINAL verdict is VETOED
    (score forced to 0) regardless of every other suite."""
    max_drawdown_limit: float = 0.40
    win_rate_floor: float = 0.25
    concentration_limit: float = 0.70
    min_assets_for_concentration: int = 3
    min_profit_factor: float = 1.0


@dataclass
class ValidationPenaltyConfig:
    """Trade-off degradation penalties vs a baseline (the anti-Goodhart veto).
    A pillar degradation coinciding with a headline improvement is amplified."""
    max_dd_worsen_tol: float = 0.15
    dd_duration_worsen_tol: float = 0.25
    win_rate_drop_tol: float = 0.05
    avg_r_drop_tol: float = 0.10
    profit_factor_drop_tol: float = 0.15
    trade_collapse_tol: float = 0.40
    concentration_rise_tol: float = 0.15
    goodhart_amplifier: float = 1.5
    reject_threshold: float = 0.35
    w_max_dd: float = 1.0
    w_dd_duration: float = 0.7
    w_win_rate: float = 1.0
    w_avg_r: float = 0.8
    w_profit_factor: float = 1.0
    w_trades: float = 0.7
    w_concentration: float = 0.9


@dataclass
class ValidationFitnessConfig:
    """Suite 8 — holistic health (the MOFP successor): balanced 0-100 score,
    kill-switches, and the baseline trade-off veto."""
    enabled: bool = True
    weights: ValidationFitnessWeightsConfig = field(default_factory=ValidationFitnessWeightsConfig)
    normalization: ValidationFitnessNormalizationConfig = field(default_factory=ValidationFitnessNormalizationConfig)
    kill_switch: ValidationKillSwitchConfig = field(default_factory=ValidationKillSwitchConfig)
    penalty: ValidationPenaltyConfig = field(default_factory=ValidationPenaltyConfig)


@dataclass
class ValidationSuiteWeightsConfig:
    """Weight of each suite in the final composite score (renormalized over the
    suites actually executed)."""
    significance: float = 0.20
    temporal: float = 0.20
    overfit: float = 0.20
    parameter: float = 0.12
    asset: float = 0.08
    execution: float = 0.08
    data: float = 0.05
    fitness: float = 0.07


@dataclass
class ValidationVerdictConfig:
    """The unified verdict fold: score bands + hard ceilings.

    Final score = weight-renormalized mean of executed suite scores; any suite
    FAIL caps the score at `fail_score_cap`; a WARN in a critical suite caps it
    at `critical_warn_cap`; a kill-switch floors it to 0 (VETOED).
    """
    certified_floor: float = 80.0   # score >= this + zero FAIL/kill/critical-WARN => CERTIFIED
    approved_floor: float = 65.0    # score >= this + zero FAIL/kill => APPROVED
    provisional_floor: float = 50.0 # score >= this + zero FAIL => PROVISIONAL (else REJECTED)
    fail_score_cap: float = 49.0    # any suite FAIL caps the composite here
    critical_warn_cap: float = 79.0 # a WARN in a critical suite caps the composite here
    critical_suites: tuple = ("significance", "overfit", "temporal")
    weights: ValidationSuiteWeightsConfig = field(default_factory=ValidationSuiteWeightsConfig)


@dataclass
class ValidationConfig:
    enabled: bool = True
    seed: int = 7                  # root seed; every stochastic recipe derives from it
    level: str = "standard"        # quick | standard | deep (see the budget trio)
    suites: tuple = ("significance", "fitness", "temporal", "overfit",
                     "parameter", "asset", "execution", "data")
    execution: ValidationExecutionConfig = field(default_factory=ValidationExecutionConfig)
    quick: ValidationBudgetConfig = field(default_factory=_budget_quick)
    standard: ValidationBudgetConfig = field(default_factory=_budget_standard)
    deep: ValidationBudgetConfig = field(default_factory=_budget_deep)
    significance: ValidationSignificanceConfig = field(default_factory=ValidationSignificanceConfig)
    temporal: ValidationTemporalConfig = field(default_factory=ValidationTemporalConfig)
    overfit: ValidationOverfitConfig = field(default_factory=ValidationOverfitConfig)
    parameter: ValidationParameterConfig = field(default_factory=ValidationParameterConfig)
    asset: ValidationAssetConfig = field(default_factory=ValidationAssetConfig)
    execution_stress: ValidationExecStressConfig = field(default_factory=ValidationExecStressConfig)
    data_stress: ValidationDataStressConfig = field(default_factory=ValidationDataStressConfig)
    fitness: ValidationFitnessConfig = field(default_factory=ValidationFitnessConfig)
    verdict: ValidationVerdictConfig = field(default_factory=ValidationVerdictConfig)

    def budget(self, level: str | None = None) -> ValidationBudgetConfig:
        """The budget for *level* (defaults to the configured level)."""
        lvl = (level or self.level).strip().lower()
        if lvl not in ("quick", "standard", "deep"):
            raise ValueError(f"unknown validation level {lvl!r} (quick|standard|deep)")
        return getattr(self, lvl)


@dataclass
class EngineConfig:
    risk: RiskConfig = field(default_factory=RiskConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    live: LiveConfig = field(default_factory=LiveConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    ledger: LedgerConfig = field(default_factory=LedgerConfig)
    fundamentals: FundamentalsConfig = field(default_factory=FundamentalsConfig)
    validation: ValidationConfig = field(default_factory=ValidationConfig)
    strategies: dict = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULT_STRATEGIES.items()})
    score_weights: dict = field(default_factory=lambda: dict(DEFAULT_SCORE_WEIGHTS))


def _apply(dc, data: dict, path: str) -> None:
    for key, value in data.items():
        if not hasattr(dc, key):
            log.warning("config: ignoring unknown key %s.%s", path, key)
            continue
        current = getattr(dc, key)
        if dataclasses.is_dataclass(current) and isinstance(value, dict):
            _apply(current, value, f"{path}.{key}")
        elif isinstance(current, tuple) and isinstance(value, (list, tuple)):
            setattr(dc, key, tuple(value))
        else:
            setattr(dc, key, value)


def _coerce_scalar(raw: str, current):
    """Coerce a string (e.g. a CLI override value) to the type of *current*.

    When ``current`` is None / a str (e.g. a brand-new strategy param) the type is
    inferred (bool -> int -> float -> str).  Tuples/lists parse a comma list.
    Raises ``ValueError`` on an unparseable boolean.
    """
    low = raw.strip().lower()
    if isinstance(current, bool):
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"cannot parse boolean from {raw!r}")
    if isinstance(current, int) and not isinstance(current, bool):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, (tuple, list)):
        vals = [_coerce_scalar(x, None) for x in raw.split(",") if x.strip()]
        return type(current)(vals)
    # current is None or a string -> infer
    if low in ("true", "false"):
        return low == "true"
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def set_path(dc, dotted: str, raw: str) -> None:
    """Apply one ``a.b.c=raw`` override onto a config object *in place*.

    Walks dataclass attributes and the ``strategies`` / ``score_weights`` dicts,
    coercing *raw* to the existing value's type (see :func:`_coerce_scalar`).  A
    missing strategy-param key is *created* (so the strategy constructor sees it
    and validates loudly); an unknown dataclass field raises ``KeyError``.  This is
    the single dotted-path setter shared by any caller that needs to override a
    typed config value from a string (e.g. the CLI's ``--set``).
    """
    parts = [p for p in dotted.split(".") if p]
    if not parts:
        raise KeyError(f"empty config key {dotted!r}")
    obj = dc
    for part in parts[:-1]:
        if dataclasses.is_dataclass(obj):
            if not hasattr(obj, part):
                raise KeyError(f"unknown config section {part!r} in {dotted!r}")
            obj = getattr(obj, part)
        elif isinstance(obj, dict):
            obj = obj.setdefault(part, {})
        else:
            raise KeyError(f"cannot descend into {part!r} of {dotted!r}")
    leaf = parts[-1]
    if dataclasses.is_dataclass(obj):
        if not hasattr(obj, leaf):
            raise KeyError(f"unknown config field {dotted!r}")
        setattr(obj, leaf, _coerce_scalar(raw, getattr(obj, leaf)))
    elif isinstance(obj, dict):
        obj[leaf] = _coerce_scalar(raw, obj.get(leaf))
    else:
        raise KeyError(f"cannot set {dotted!r}")
