"""Analytical Vector JSONL Ledger — typed schema definitions.

Every JSONL row conforms to either ``SignalRow`` (Phase 1: full features,
written at signal generation time) or ``UpdateRow`` (Phase 2: lifecycle
transitions, sizing, execution outcomes — written later, never carrying
features).  Joining on ``signal_id`` reconstructs the complete lifecycle
without lookahead bias.
"""
from __future__ import annotations

from typing import Literal, Optional, TypedDict

# ──────────────────────────────────────────────────────────────────
# Literal unions (enum-equivalent for TypedDict fields)
# ──────────────────────────────────────────────────────────────────
LifecycleState = Literal[
    "GENERATED",
    "VETOED",
    "STALE",
    "QUALIFIED",
    "BLOCKED_LIMIT",
    "BLOCKED_DUPLICATE",
    "BLOCKED_SIZING",
    "FILLED",
    "TP1_HIT",
    "TRAILING",
    "CLOSED",
]

RowType = Literal["signal", "update"]

Direction = Literal["long", "short"]

ExitReason = Literal[
    "stop",
    "stop_gap",
    "tp1",
    "target",
    "trailing_stop",
    "end_of_data",
]

StrategyName = Literal["breakout", "squeeze", "momentum"]

SCHEMA_VERSION = 1

# ──────────────────────────────────────────────────────────────────
# Nested groups
# ──────────────────────────────────────────────────────────────────


class Metadata(TypedDict):
    signal_id: str          # UUID v4 — primary key across rows
    row_type: RowType       # "signal" (Phase 1) or "update" (Phase 2)
    row_ts: str             # ISO-8601 wall-clock time of this write
    version: int            # schema version


class LifecycleInfo(TypedDict, total=False):
    state: LifecycleState
    veto_reason: Optional[str]
    state_ts: str           # ISO-8601 timestamp of this state transition


class SignalIdentity(TypedDict):
    ts: str                 # bar close timestamp (ISO-8601)
    symbol: str
    timeframe: str
    strategy: str
    direction: Direction


class PriceSnapshot(TypedDict):
    open: float
    high: float
    low: float
    close: float
    volume: float
    ema_trend: Optional[float]


class VolatilitySnapshot(TypedDict):
    atr: float
    natr: float
    natr_rank: Optional[float]


class MomentumTrendSnapshot(TypedDict):
    adx: Optional[float]
    plus_di: Optional[float]
    minus_di: Optional[float]
    rsi: Optional[float]
    vol_z: Optional[float]
    rs_mom: Optional[float]


class CrossSectionalSnapshot(TypedDict):
    rs_rank: float
    universe_size: int


class FundamentalsSnapshot(TypedDict):
    """News/event state at signal time — causal: only headlines published at
    or before the bar close and ex-ante scheduled events contribute."""
    sentiment: Optional[float]      # aggregate sentiment in [-1, 1]
    news_count: int                 # relevant headlines in the lookback
    blackout_event: Optional[str]   # active blackout event name, if any
    hours_to_event: Optional[float] # signed hours until that event
    component: Optional[float]      # direction-aligned [0, 1] "news" component


class FeaturesVector(TypedDict):
    price: PriceSnapshot
    volatility: VolatilitySnapshot
    momentum_trend: MomentumTrendSnapshot
    cross_sectional: CrossSectionalSnapshot
    strategy_features: Optional[dict]
    fundamentals: Optional[FundamentalsSnapshot]


class ScoringComponents(TypedDict):
    trend: float
    momentum: float
    volume: float
    quality: float
    structure: float
    rs: float


class ScoringSnapshot(TypedDict):
    components: ScoringComponents
    weights: dict
    composite_score: float
    grade: str


class RiskLevels(TypedDict):
    entry: float
    stop: float
    initial_stop: float
    targets: list
    risk_per_unit: float
    stop_atr_mult: float
    risk_pct: float


class SizingSnapshot(TypedDict, total=False):
    equity_at_signal: float
    qty: float
    notional: float
    position_pct: float
    fill_price: float
    slippage_bps: float          # configured static slippage (reference)
    commission_bps: float
    entry_fee: float
    calculated_impact_bps: float # TCA square-root market-impact on the entry fill
    applied_slippage_bps: float  # total adverse bps actually applied to the fill
    partial_fill_reduction: bool # entry was capacity-capped (participation ceiling)


class ExitFillRecord(TypedDict, total=False):
    ts: str
    price: float
    qty: float
    reason: str
    fee: float
    impact_bps: float            # TCA market-impact charged on this exit


class ExecutionOutcome(TypedDict, total=False):
    fill_ts: str
    exits: list
    exit_ts: str
    avg_exit_price: float
    pnl_gross: float
    pnl_net: float
    total_fees: float
    r_multiple: float
    bars_held: Optional[float]
    high_water: float
    final_stop: float
    tp1_done: bool
    terminal_reason: str
    entry_impact_bps: float      # TCA market-impact on the entry fill
    avg_exit_impact_bps: float   # qty-weighted TCA market-impact across exits


# ──────────────────────────────────────────────────────────────────
# Top-level row types
# ──────────────────────────────────────────────────────────────────


class SignalRow(TypedDict):
    """Phase 1: written at signal generation time with the full features
    vector.  This is the primary analytical record."""
    meta: Metadata
    signal: SignalIdentity
    lifecycle: LifecycleInfo
    features: FeaturesVector
    scoring: ScoringSnapshot
    risk: RiskLevels


class UpdateRow(TypedDict, total=False):
    """Phase 2: written at execution gate / position management / terminal.
    References the original signal_id.  Features are NEVER repeated here."""
    meta: Metadata
    lifecycle: LifecycleInfo
    sizing: SizingSnapshot
    execution: ExecutionOutcome
