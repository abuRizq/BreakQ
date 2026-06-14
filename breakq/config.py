"""Configuration: typed defaults, optionally overridden by a YAML file."""
from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field

import yaml

log = logging.getLogger(__name__)

DEFAULT_SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "ADAUSDT", "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT",
]

DEFAULT_STRATEGIES = {
    "breakout": {"enabled": True},
    "squeeze": {"enabled": True},
    "momentum": {"enabled": True},
}

DEFAULT_SCORE_WEIGHTS = {
    "trend": 0.22,
    "momentum": 0.18,
    "volume": 0.18,
    "quality": 0.18,
    "structure": 0.14,
    "rs": 0.10,
    "news": 0.0,    # sentiment component; >0 only matters with fundamentals enabled
}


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


@dataclass
class ExecutionConfig:
    slippage_bps: float = 5.0           # adverse slippage on market/stop fills
    commission_bps: float = 10.0        # per-side commission (taker)
    tp1_fraction: float = 0.5           # fraction scaled out at first target
    breakeven_after_tp1: bool = True
    trail_atr_mult: float = 3.0         # chandelier trail distance in ATRs
    trail_from_entry: bool = False      # trail immediately vs. only after TP1
    exit_at_final_target: bool = True   # take remainder off at last R target


@dataclass
class ScanConfig:
    provider: str = "binance"
    symbols: list = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    timeframe: str = "4h"
    lookback_bars: int = 420            # bars fetched per scan (>=210 for trend filter)
    poll_seconds: int = 300
    cooldown_bars: int = 12             # min bars between repeat signals per (sym, strat, dir)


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


@dataclass
class EngineConfig:
    risk: RiskConfig = field(default_factory=RiskConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    ledger: LedgerConfig = field(default_factory=LedgerConfig)
    fundamentals: FundamentalsConfig = field(default_factory=FundamentalsConfig)
    qsim: QSIMConfig = field(default_factory=QSIMConfig)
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


def load_config(path: str | None = None) -> EngineConfig:
    cfg = EngineConfig()
    if not path:
        return cfg
    with open(path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"config file {path} must contain a YAML mapping")

    strategies = data.pop("strategies", None)
    if isinstance(strategies, dict):
        for name, params in strategies.items():
            merged = dict(cfg.strategies.get(name, {"enabled": True}))
            merged.update(params or {})
            cfg.strategies[name] = merged
    weights = data.pop("score_weights", None)
    if isinstance(weights, dict):
        cfg.score_weights.update(weights)

    _apply(cfg, data, "config")
    return cfg
