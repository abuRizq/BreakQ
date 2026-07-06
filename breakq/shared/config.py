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


# ── QSIM: Quantitative Stress-test & Structural Immunity Matrix ──────────────
# A firewall against illusory profits / curve-fitting.  Four engines (each a
# dataclass below) run the *same* backtest pipeline under adversarial inputs and
# emit a PASS / WARN / FAIL verdict.  All defaults are conservative,
# institutional-grade thresholds; tune via a `qsim:` block in YAML.  See
# breakq/qsim/ for the engine implementations.
@dataclass
class QSIMPerturbationConfig:
    """Engine 1 — Parameter Perturbation (the Fragility Scanner / lucky-cell detector)."""
    enabled: bool = True
    noise: float = 0.10              # +/- relative perturbation envelope per param
    samples: int = 32               # joint Monte-Carlo perturbations of the param vector
    grid_points: int = 4            # per-parameter 1-D sensitivity scan points
    metric: str = "sharpe"          # primary metric judged for the plateau
    min_pass_rate: float = 0.70     # >= this fraction of perturbations must stay profitable
    min_median_ratio: float = 0.55  # median(perturbed metric) / baseline must be >= this
    max_cv: float = 0.60            # coefficient of variation cap (needle = high dispersion)
    profit_sharpe_floor: float = 0.0  # a perturbation is "profitable" if sharpe > this ...
    profit_pf_floor: float = 1.0      # ... and profit_factor > this
    params: list = field(default_factory=list)  # [] = auto: every numeric scalar param of enabled strategies


@dataclass
class QSIMWalkForwardConfig:
    """Engine 2 — Walk-Forward Degradation (the Lookahead / overfit detector)."""
    enabled: bool = True
    n_splits: int = 5               # number of sequential folds across the timeline
    scheme: str = "anchored"        # anchored (expanding IS) | rolling (1:1 trailing IS)
    metric: str = "sharpe"
    min_wfe: float = 0.30           # walk-forward efficiency floor: mean(OOS)/mean(IS)
    max_degradation: float = 0.75   # max mean fractional Sharpe drop IS->OOS before WARN
    oos_sharpe_floor: float = 0.25  # OOS mean Sharpe hard floor (collapse => FAIL)
    min_oos_trades: int = 5         # OOS windows with fewer trades are excluded as non-evaluable


@dataclass
class QSIMLeaveOneOutConfig:
    """Engine 3 — Leave-One-Out Cross-Validation (the Asset-Bias Shield)."""
    enabled: bool = True
    max_pnl_share: float = 0.50     # max share of total positive PnL any single asset may own
    min_remaining_pf: float = 1.0   # dropping any one asset must leave PF >= this
    require_profitable_without_any: bool = True  # remaining book must stay net-positive


@dataclass
class QSIMSignificanceConfig:
    """Engine 4 — Statistical Significance Gate (the Noise Filter)."""
    enabled: bool = True
    min_trades: int = 30            # hard floor on total trade count
    min_trades_per_leg: int = 20    # hard floor per strategy leg (catches thin overlays)
    alpha: float = 0.05             # significance level for the mean-R t-test
    bootstrap: int = 2000           # bootstrap resamples for the Sharpe/mean-R CI (0 = off)


@dataclass
class QSIMConfig:
    enabled: bool = True
    seed: int = 7                   # RNG seed -> perturbation + bootstrap are reproducible
    fail_fast: bool = False         # stop at the first FAIL instead of running every engine
    perturbation: QSIMPerturbationConfig = field(default_factory=QSIMPerturbationConfig)
    walkforward: QSIMWalkForwardConfig = field(default_factory=QSIMWalkForwardConfig)
    leave_one_out: QSIMLeaveOneOutConfig = field(default_factory=QSIMLeaveOneOutConfig)
    significance: QSIMSignificanceConfig = field(default_factory=QSIMSignificanceConfig)


# ── MOFP: Multi-Objective Fitness & Penalty Engine ──────────────────────────
# A holistic "Health Supervisor" that defends against Metric Tunnel Vision
# (Goodhart's Law): optimizing one headline number (returns / Sharpe) while
# silently destroying other structural pillars (win rate, drawdown duration,
# trade frequency).  MOFP blends GROWTH + CAPITAL-PROTECTION + OPERATIONAL-HEALTH
# into one 0-100 fitness score, applies trade-off degradation penalties when
# comparing an update against a baseline, and enforces absolute kill-switches
# that zero the score regardless of PnL.  All defaults are conservative,
# institutional-grade thresholds; tune via a `mofp:` block in YAML.  See
# breakq/mofp/ for the implementation.
@dataclass
class MOFPWeightsConfig:
    """Top-level weights of the three fitness categories (need not sum to 1;
    they are renormalized).  Each category blends its own sub-metrics."""
    growth: float = 0.35              # CAGR + profit factor
    capital_protection: float = 0.35  # max-drawdown depth + drawdown duration
    operational_health: float = 0.30  # win rate + avg R + trade frequency


@dataclass
class MOFPNormalizationConfig:
    """Saturating thresholds that map each raw metric onto a [0, 1] sub-score,
    plus the within-category sub-weights.  A metric at/above its *target*
    scores 1.0; at/below its *floor* scores 0.0 (linear ramp between)."""
    # Growth
    cagr_floor: float = 0.0          # 0% CAGR -> 0.0
    cagr_target: float = 0.50        # +50%/yr -> 1.0
    pf_floor: float = 1.0            # breakeven PF -> 0.0
    pf_target: float = 2.0           # PF 2.0 -> 1.0
    w_cagr: float = 0.5
    w_pf: float = 0.5
    # Capital protection (lower is better -> inverted ramp)
    max_dd_good: float = 0.0         # 0% drawdown -> 1.0
    max_dd_bad: float = 0.30         # 30% drawdown -> 0.0
    dd_duration_good_frac: float = 0.0   # 0% of history underwater -> 1.0
    dd_duration_bad_frac: float = 0.50   # 50%+ of history underwater -> 0.0
    w_max_dd: float = 0.6
    w_dd_duration: float = 0.4
    # Operational health
    win_rate_floor: float = 0.30     # 30% win rate -> 0.0
    win_rate_target: float = 0.60    # 60% -> 1.0
    avg_r_floor: float = 0.0         # 0R expectancy -> 0.0
    avg_r_target: float = 0.50       # +0.5R -> 1.0
    trade_freq_floor: float = 4.0    # <4 trades/yr -> 0.0 (extreme inactivity)
    trade_freq_target: float = 24.0  # 24 trades/yr -> 1.0
    trade_freq_hyper: float = 1500.0 # above this, soft over-trading decay
    w_win_rate: float = 0.34
    w_avg_r: float = 0.33
    w_trade_freq: float = 0.33


@dataclass
class MOFPKillSwitchConfig:
    """Absolute operational floors.  Violating ANY one forces the fitness score
    to 0 and the status to NON_VIABLE, regardless of headline PnL / Sharpe."""
    max_drawdown_limit: float = 0.40   # |max DD| > 40% -> non-viable (institutional ruin)
    win_rate_floor: float = 0.25       # win rate < 25% -> psychologically untradeable
    concentration_limit: float = 0.70  # one asset owns > 70% of positive PnL -> toxic
    min_assets_for_concentration: int = 3  # concentration gate needs a real universe
    min_profit_factor: float = 1.0     # PF <= 1 (loses money) -> non-viable


@dataclass
class MOFPPenaltyConfig:
    """Trade-off Degradation (the Veto System).  When a *new* result is compared
    against a *baseline*, each pillar that degrades beyond its tolerance accrues
    a penalty; a degradation that coincides with a headline improvement (the
    Goodhart signature) is amplified.  The aggregate penalty (0-1) discounts the
    fitness score; crossing ``reject_threshold`` marks the update REJECTED."""
    max_dd_worsen_tol: float = 0.15     # relative deepening of |max DD| allowed
    dd_duration_worsen_tol: float = 0.25  # relative growth of drawdown duration allowed
    win_rate_drop_tol: float = 0.05     # absolute win-rate drop allowed
    avg_r_drop_tol: float = 0.10        # absolute avg-R drop allowed
    profit_factor_drop_tol: float = 0.15  # relative PF drop allowed
    trade_collapse_tol: float = 0.40    # relative drop in trade count allowed
    concentration_rise_tol: float = 0.15  # absolute rise in top-asset PnL share allowed
    goodhart_amplifier: float = 1.5     # multiplier when a pillar degrades AND headline improves
    reject_threshold: float = 0.35      # aggregate penalty -> status REJECTED
    # pillar weights (relative importance in the aggregate penalty)
    w_max_dd: float = 1.0
    w_dd_duration: float = 0.7
    w_win_rate: float = 1.0
    w_avg_r: float = 0.8
    w_profit_factor: float = 1.0
    w_trades: float = 0.7
    w_concentration: float = 0.9


@dataclass
class MOFPConfig:
    enabled: bool = True
    healthy_floor: float = 70.0        # score >= this -> HEALTHY
    acceptable_floor: float = 50.0     # score >= this -> ACCEPTABLE (else WEAK)
    weights: MOFPWeightsConfig = field(default_factory=MOFPWeightsConfig)
    normalization: MOFPNormalizationConfig = field(default_factory=MOFPNormalizationConfig)
    kill_switch: MOFPKillSwitchConfig = field(default_factory=MOFPKillSwitchConfig)
    penalty: MOFPPenaltyConfig = field(default_factory=MOFPPenaltyConfig)


# ── WFO-CV: Hybrid Cross-Validation & Temporal Isolation Engine ──────────────
# A statistically rigorous, institutional-grade validation protocol that sits
# ABOVE a single backtest.  Where QSIM perturbs the inputs of one chronological
# run and MOFP audits its holistic health, WFO-CV attacks the most dangerous
# illusion of all: that a strategy's edge is real when it was in fact a property
# of ONE specific path through history.  It re-runs the *same* production
# pipeline (the core no-lookahead invariant) under three temporal periods —
#   1. WFO       overlapping rolling/expanding train→OOS windows (Temporal Validator)
#   2. Purged CV purged K-fold + a Probabilistic / Deflated-Sharpe bias audit
#   3. CPCV      thousands of synthetic trajectories recombined from real purged
#                OOS blocks (Path Simulator) → an OOS metric *distribution*
# — and folds them into one deterministic institutional verdict.  All slicing is
# on REAL historical data (the synthetic *paths* of CPCV are recombinations of
# real blocks, never fabricated prices).  See breakq/wfocv/ for the engines.
@dataclass
class WFOCVWalkForwardConfig:
    """Engine 1 — Overlapping Walk-Forward Optimizer (the Temporal Validator)."""
    enabled: bool = True
    train_months: float = 24.0       # in-sample window length
    test_months: float = 6.0         # out-of-sample (OOS) window length
    step_months: float = 6.0         # advance per fold (overlap = train - step months)
    scheme: str = "rolling"          # rolling (fixed-length train) | anchored (expanding train)
    metric: str = "sharpe"           # primary degradation metric
    min_oos_expectancy: float = 0.0  # mean OOS avg-R must strictly exceed this
    min_positive_fraction: float = 0.60  # >= this share of OOS folds must be net-positive
    min_wfe: float = 0.30            # walk-forward efficiency floor = mean(OOS)/mean(IS)
    oos_sharpe_floor: float = 0.0    # mean OOS metric hard floor (collapse => FAIL)
    max_degradation: float = 0.75    # max mean fractional IS->OOS metric drop before WARN
    min_oos_trades: int = 5          # OOS folds with fewer trades are non-evaluable


@dataclass
class WFOCVPurgedConfig:
    """Engine 2 — Purged K-Fold CV & Bias Audit (PSR / Deflated Sharpe Ratio).

    Purged K-fold removes boundary leakage; the audit then haircuts the observed
    Sharpe for non-normality AND for multiple-testing selection bias (the
    Deflated Sharpe Ratio), the canonical defence against an over-fit headline.
    """
    enabled: bool = True
    n_folds: int = 6                 # contiguous purged OOS folds across the timeline
    embargo_frac: float = 0.01       # embargo as a fraction of fold bars (leakage gap at the seam)
    purge_bars: int = 0              # extra bars trimmed at each fold edge (0 => warmup-driven)
    n_trials: int = 0                # DSR multiple-testing trial count = how many strategy
                                     # CONFIGS were searched (0 => stable DSR_DEFAULT_TRIALS, not
                                     # n_folds: a CV fold count is not a search count). Set to your
                                     # real config-search breadth for a calibrated over-fit haircut.
    min_psr: float = 0.90            # Probabilistic Sharpe floor P[SR>0]; below => not significant
    min_dsr: float = 0.50            # Deflated Sharpe floor (multiple-testing-adjusted) => FAIL below
    min_positive_fraction: float = 0.55  # >= this share of folds net-positive
    metric: str = "sharpe"


@dataclass
class WFOCVCPCVConfig:
    """Engine 3 — Combinatorial Purged Cross-Validation (the Path Simulator)."""
    enabled: bool = True
    n_groups: int = 12               # N contiguous purged blocks of the real timeline
    test_groups: int = 6             # k blocks recombined per synthetic path => C(N,k) paths
    embargo_frac: float = 0.01       # embargo trimmed at each block's trailing seam
    purge_bars: int = 0              # extra bars trimmed per block edge (0 => warmup-driven)
    max_paths: int = 5000            # hard cap on enumerated/sampled paths
    target_paths: int = 1000         # top up with seeded block-bootstrap resamples to reach this
    min_group_bars: int = 0          # min bars/block (0 => warmup_bars + 60); N shrinks if history is short
    min_profitable_fraction: float = 0.60  # >= this share of paths net-positive => robust
    min_median_sharpe: float = 0.30  # median path Sharpe floor (collapse => FAIL)
    drawdown_ruin: float = 0.40      # 5th-percentile path MaxDD worse than this => tail-risk FAIL


@dataclass
class WFOCVConfig:
    enabled: bool = True
    seed: int = 7                    # RNG seed -> CPCV path sampling is reproducible
    # Final-verdict banding over the composite robustness index (0-100).  These
    # produce the deterministic 5-level institutional verdict.
    institutional_floor: float = 80.0  # all-PASS & index >= this => INSTITUTIONAL_GRADE
    robust_floor: float = 65.0         # all-PASS & index >= this => ROBUST
    deployable_floor: float = 50.0     # no-FAIL & index >= this => DEPLOYABLE
    overfit_ceiling: float = 35.0      # a FAIL with index below this => OVERFIT (else WEAK)
    walkforward: WFOCVWalkForwardConfig = field(default_factory=WFOCVWalkForwardConfig)
    purged_cv: WFOCVPurgedConfig = field(default_factory=WFOCVPurgedConfig)
    cpcv: WFOCVCPCVConfig = field(default_factory=WFOCVCPCVConfig)


# ── Robustness Framework: the unified validation layer ──────────────────────
# A facade over the three isolated protocols.  It runs QSIM (structural
# immunity), MOFP (holistic health) and WFO-CV (temporal isolation) over one
# universe and folds their heterogeneous verdicts into a single deterministic
# 6-level verdict (CERTIFIED / ROBUST / CONDITIONAL / FRAGILE / NON_VIABLE /
# INCONCLUSIVE) with a strict "worst-gate is a hard ceiling" rule plus a
# weighted composite robustness index.  See breakq/application/robustness/.
@dataclass
class RobustnessWeightsConfig:
    """Weights of each protocol in the composite robustness index (need not sum
    to 1; renormalized over the protocols actually evaluated)."""
    qsim: float = 0.34       # structural immunity (anti-overfitting)
    mofp: float = 0.33       # holistic health (anti-Goodhart)
    wfocv: float = 0.33      # temporal isolation (anti-path-dependence)


@dataclass
class RobustnessConfig:
    enabled: bool = True
    # Composite robustness index (0-100) required for CERTIFIED when every gate
    # PASSes; below it an all-PASS strategy is graded ROBUST.
    certified_floor: float = 80.0
    # Which protocols the unified run drives by default (each still honors its own
    # `enabled` flag).  A YAML list overrides this tuple.
    protocols: tuple = ("qsim", "mofp", "wfocv")
    weights: RobustnessWeightsConfig = field(default_factory=RobustnessWeightsConfig)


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
    qsim: QSIMConfig = field(default_factory=QSIMConfig)
    mofp: MOFPConfig = field(default_factory=MOFPConfig)
    wfocv: WFOCVConfig = field(default_factory=WFOCVConfig)
    robustness: RobustnessConfig = field(default_factory=RobustnessConfig)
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
