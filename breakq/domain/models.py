"""Core domain models: Signal, Position, Trade."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

LONG = "long"
SHORT = "short"


def dir_sign(direction: str) -> int:
    if direction == LONG:
        return 1
    if direction == SHORT:
        return -1
    raise ValueError(f"invalid direction {direction!r}")


def _iso(ts) -> str:
    if isinstance(ts, str):
        return ts
    return ts.isoformat()


@dataclass(frozen=True)
class Signal:
    """An actionable trade setup emitted by a strategy at a closed bar."""

    ts: datetime
    symbol: str
    timeframe: str
    strategy: str
    direction: str  # "long" | "short"
    entry: float
    stop: float
    targets: tuple
    atr: float
    score: float
    grade: str
    components: dict = field(default_factory=dict)
    signal_id: str = ""

    @property
    def sign(self) -> int:
        return dir_sign(self.direction)

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry - self.stop)

    def to_dict(self) -> dict:
        return {
            "ts": _iso(self.ts),
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "strategy": self.strategy,
            "direction": self.direction,
            "entry": self.entry,
            "stop": self.stop,
            "targets": list(self.targets),
            "atr": self.atr,
            "score": round(self.score, 2),
            "grade": self.grade,
            "components": {k: round(float(v), 4) for k, v in self.components.items()},
            "signal_id": self.signal_id,
        }


@dataclass
class ExitFill:
    ts: datetime
    price: float
    qty: float
    reason: str
    impact_bps: float = 0.0  # TCA square-root market-impact charged on this exit


@dataclass
class Position:
    """An open simulated position with full lifecycle state."""

    symbol: str
    direction: str
    qty: float
    entry_price: float
    entry_ts: datetime
    stop: float
    targets: list
    atr: float
    strategy: str
    score: float
    initial_qty: float
    initial_stop: float
    tp1_done: bool = False
    high_water: float = 0.0  # best close in favor of the position
    fees_paid: float = 0.0
    realized_gross: float = 0.0
    last_managed_ts: datetime | None = None
    exits: list = field(default_factory=list)
    signal_id: str = ""
    _trailing_emitted: bool = False  # internal: track if TRAILING update was written
    # ── TCA execution telemetry (set by the simulator at entry) ──
    entry_impact_bps: float = 0.0        # square-root market-impact on the entry fill
    entry_slippage_bps: float = 0.0      # total adverse bps applied to the entry fill
    entry_partial_reduction: bool = False  # entry was capacity-capped (partial fill)
    tca_aum_scale: float = 1.0           # simulated_capital / entry equity (reused for exits)
    # ── Futures / margin state (set by the simulator at entry; 0/None in spot mode) ──
    leverage: float = 1.0                # account leverage applied to this position
    initial_margin: float = 0.0          # collateral reserved = notional / leverage
    liq_price: float = 0.0               # mark-price level that triggers liquidation (0 = none)
    funding_paid: float = 0.0            # cumulative perpetual funding paid (>0) / received (<0)
    last_funding_ts: datetime | None = None  # last bar timestamp funding was settled through
    last_swap_ts: datetime | None = None     # last bar timestamp CFD swap was settled through

    @property
    def sign(self) -> int:
        return dir_sign(self.direction)

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry_price - self.initial_stop)

    def notional(self, price: float | None = None) -> float:
        """Mark notional = |qty| * mark price (entry price when none supplied)."""
        px = self.entry_price if price is None else price
        return abs(self.qty) * float(px)

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "direction": self.direction,
            "qty": self.qty,
            "entry_price": self.entry_price,
            "entry_ts": _iso(self.entry_ts),
            "stop": self.stop,
            "targets": list(self.targets),
            "atr": self.atr,
            "strategy": self.strategy,
            "score": self.score,
            "initial_qty": self.initial_qty,
            "initial_stop": self.initial_stop,
            "tp1_done": self.tp1_done,
            "high_water": self.high_water,
            "fees_paid": self.fees_paid,
            "realized_gross": self.realized_gross,
            "last_managed_ts": _iso(self.last_managed_ts) if self.last_managed_ts else None,
            "signal_id": self.signal_id,
            "leverage": self.leverage,
            "initial_margin": self.initial_margin,
            "liq_price": self.liq_price,
            "funding_paid": self.funding_paid,
            "last_funding_ts": _iso(self.last_funding_ts) if self.last_funding_ts else None,
            "last_swap_ts": _iso(self.last_swap_ts) if self.last_swap_ts else None,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        import pandas as pd

        return cls(
            symbol=d["symbol"],
            direction=d["direction"],
            qty=float(d["qty"]),
            entry_price=float(d["entry_price"]),
            entry_ts=pd.Timestamp(d["entry_ts"]),
            stop=float(d["stop"]),
            targets=list(d["targets"]),
            atr=float(d["atr"]),
            strategy=d["strategy"],
            score=float(d["score"]),
            initial_qty=float(d["initial_qty"]),
            initial_stop=float(d["initial_stop"]),
            tp1_done=bool(d.get("tp1_done", False)),
            high_water=float(d.get("high_water", d["entry_price"])),
            fees_paid=float(d.get("fees_paid", 0.0)),
            realized_gross=float(d.get("realized_gross", 0.0)),
            last_managed_ts=pd.Timestamp(d["last_managed_ts"]) if d.get("last_managed_ts") else None,
            signal_id=d.get("signal_id", ""),
            leverage=float(d.get("leverage", 1.0)),
            initial_margin=float(d.get("initial_margin", 0.0)),
            liq_price=float(d.get("liq_price", 0.0)),
            funding_paid=float(d.get("funding_paid", 0.0)),
            last_funding_ts=pd.Timestamp(d["last_funding_ts"]) if d.get("last_funding_ts") else None,
            last_swap_ts=pd.Timestamp(d["last_swap_ts"]) if d.get("last_swap_ts") else None,
        )


@dataclass
class Trade:
    """A completed round-trip trade (entry fill through final exit fill)."""

    symbol: str
    strategy: str
    direction: str
    entry_ts: datetime
    exit_ts: datetime
    entry_price: float
    exit_price: float  # quantity-weighted average exit
    qty: float  # initial quantity
    pnl: float  # net of all fees
    fees: float
    r_multiple: float
    reason: str  # final exit reason
    bars_held: float | None = None
    score: float = 0.0
    funding: float = 0.0  # perpetual funding component of pnl (>0 paid, <0 received)

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "strategy": self.strategy,
            "direction": self.direction,
            "entry_ts": _iso(self.entry_ts),
            "exit_ts": _iso(self.exit_ts),
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "qty": self.qty,
            "pnl": round(self.pnl, 6),
            "fees": round(self.fees, 6),
            "funding": round(self.funding, 6),
            "r_multiple": round(self.r_multiple, 4),
            "reason": self.reason,
            "bars_held": self.bars_held,
            "score": round(self.score, 2),
        }
