"""Feature extraction helpers that build ledger rows from in-memory objects.

Each function constructs a self-contained JSONL dict conforming to the
``schema.py`` types.  Phase 1 rows (``build_signal_row``) capture the full
features vector at signal generation time.  Phase 2 rows (``build_*_update``)
carry only lifecycle transitions and execution data — **never** features.
"""
from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone

import pandas as pd

from ..models import Position, Signal, Trade
from .schema import SCHEMA_VERSION


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe(v) -> object:
    """Convert NaN/Inf to None for JSON safety."""
    if v is None:
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, (int, bool, str)):
        return v
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _iso(ts) -> str:
    if isinstance(ts, str):
        return ts
    if hasattr(ts, "isoformat"):
        return ts.isoformat()
    return str(ts)


def generate_signal_id() -> str:
    """Generate a new UUID v4 signal identifier."""
    return str(uuid.uuid4())


# ──────────────────────────────────────────────────────────────────
# Phase 1: Signal Row (full features vector)
# ──────────────────────────────────────────────────────────────────

def _extract_strategy_features(fdf: pd.DataFrame, i: int, strategy: str) -> dict | None:
    """Pull strategy-specific columns from the enriched frame at bar i."""
    row = fdf.iloc[i]

    if strategy == "breakout":
        cols = {"bo_hi": None, "bo_lo": None}
        for c in cols:
            if c in fdf.columns:
                cols[c] = _safe(row.get(c))
        # Derived: extension and channel width in ATRs
        atr_v = _safe(row.get("atr"))
        close = _safe(row.get("close"))
        if atr_v and close and atr_v > 0:
            bo_hi = cols.get("bo_hi")
            bo_lo = cols.get("bo_lo")
            if bo_hi is not None and bo_lo is not None:
                cols["channel_width_atr"] = round((bo_hi - bo_lo) / atr_v, 4)
        return cols

    if strategy == "squeeze":
        out = {}
        for c in ("sq_on", "sq_dur", "sq_ratio", "sq_mom"):
            if c in fdf.columns:
                val = row.get(c)
                if c == "sq_on":
                    out[c] = bool(val) if val is not None else None
                elif c == "sq_dur":
                    out[c] = int(val) if val is not None and math.isfinite(float(val)) else None
                else:
                    out[c] = _safe(val)
        # Derived: is momentum expanding?
        if "sq_mom" in fdf.columns and i > 0:
            mom_now = _safe(row.get("sq_mom"))
            mom_prev = _safe(fdf.iloc[i - 1].get("sq_mom"))
            if mom_now is not None and mom_prev is not None:
                out["sq_mom_expanding"] = abs(mom_now) > abs(mom_prev)
        return out

    if strategy == "momentum":
        out = {}
        for c in ("mo_ef", "mo_em", "mo_es", "mo_pb_l", "mo_pb_s"):
            if c in fdf.columns:
                out[c] = _safe(row.get(c))
        # Derived: EMA stack spread in ATRs
        atr_v = _safe(row.get("atr"))
        ef = out.get("mo_ef")
        es = out.get("mo_es")
        if atr_v and ef is not None and es is not None and atr_v > 0:
            out["ema_stack_spread_atr"] = round((ef - es) / atr_v, 4)
        return out

    return None


def build_signal_row(
    signal: Signal,
    fdf: pd.DataFrame,
    i: int,
    components: dict,
    weights: dict,
    rs_rank_val: float,
    universe_size: int,
    state: str,
    risk_cfg,
    veto_reason: str | None = None,
    fundamentals: dict | None = None,
) -> dict:
    """Build a Phase 1 ledger row with the full features vector.

    This row is self-contained and uses **only** information available at
    bar ``i`` — no future data is referenced.
    """
    row = fdf.iloc[i]

    return {
        "meta": {
            "signal_id": signal.signal_id,
            "row_type": "signal",
            "row_ts": _now_iso(),
            "version": SCHEMA_VERSION,
        },
        "signal": {
            "ts": _iso(fdf.index[i]),
            "symbol": signal.symbol,
            "timeframe": signal.timeframe,
            "strategy": signal.strategy,
            "direction": signal.direction,
        },
        "lifecycle": {
            "state": state,
            "veto_reason": veto_reason,
            "state_ts": _iso(fdf.index[i]),
        },
        "features": {
            "price": {
                "open": _safe(row.get("open")),
                "high": _safe(row.get("high")),
                "low": _safe(row.get("low")),
                "close": _safe(row.get("close")),
                "volume": _safe(row.get("volume")),
                "ema_trend": _safe(row.get("ema_trend")),
            },
            "volatility": {
                "atr": _safe(row.get("atr")),
                "natr": _safe(row.get("natr")),
                "natr_rank": _safe(row.get("natr_rank")),
            },
            "momentum_trend": {
                "adx": _safe(row.get("adx")),
                "plus_di": _safe(row.get("plus_di")),
                "minus_di": _safe(row.get("minus_di")),
                "rsi": _safe(row.get("rsi")),
                "vol_z": _safe(row.get("vol_z")),
                "rs_mom": _safe(row.get("rs_mom")),
            },
            "cross_sectional": {
                "rs_rank": _safe(rs_rank_val) or 0.5,
                "universe_size": universe_size,
            },
            "strategy_features": _extract_strategy_features(fdf, i, signal.strategy),
            "fundamentals": fundamentals,
        },
        "scoring": {
            "components": {k: round(float(v), 4) for k, v in components.items()
                          if v is not None and math.isfinite(float(v))},
            "weights": dict(weights),
            "composite_score": round(signal.score, 2),
            "grade": signal.grade,
        },
        "risk": {
            "entry": signal.entry,
            "stop": signal.stop,
            "initial_stop": signal.stop,
            "targets": list(signal.targets),
            "risk_per_unit": signal.risk_per_unit,
            "stop_atr_mult": float(risk_cfg.stop_atr_mult),
            "risk_pct": float(risk_cfg.risk_per_trade),
        },
    }


# ──────────────────────────────────────────────────────────────────
# Phase 2: Update Rows (lifecycle transitions only)
# ──────────────────────────────────────────────────────────────────

def build_blocked_update(signal_id: str, state: str, reason: str, ts=None) -> dict:
    """Phase 2 row for execution-gate blocks (BLOCKED_LIMIT, BLOCKED_DUPLICATE,
    BLOCKED_SIZING)."""
    return {
        "meta": {
            "signal_id": signal_id,
            "row_type": "update",
            "row_ts": _now_iso(),
            "version": SCHEMA_VERSION,
        },
        "lifecycle": {
            "state": state,
            "veto_reason": reason,
            "state_ts": _iso(ts) if ts else _now_iso(),
        },
    }


def build_filled_update(signal_id: str, pos: Position, fill_price: float,
                        equity: float, exec_cfg, ts=None) -> dict:
    """Phase 2 row for a successful position fill."""
    notional = pos.qty * fill_price
    return {
        "meta": {
            "signal_id": signal_id,
            "row_type": "update",
            "row_ts": _now_iso(),
            "version": SCHEMA_VERSION,
        },
        "lifecycle": {
            "state": "FILLED",
            "state_ts": _iso(ts) if ts else _now_iso(),
        },
        "sizing": {
            "equity_at_signal": round(equity, 2),
            "qty": pos.qty,
            "notional": round(notional, 2),
            "position_pct": round(notional / equity, 4) if equity > 0 else 0.0,
            "fill_price": fill_price,
            "slippage_bps": float(exec_cfg.slippage_bps),
            "commission_bps": float(exec_cfg.commission_bps),
            "entry_fee": round(pos.fees_paid, 6),
            # ── TCA execution telemetry ──
            "calculated_impact_bps": round(float(getattr(pos, "entry_impact_bps", 0.0)), 4),
            "applied_slippage_bps": round(float(getattr(pos, "entry_slippage_bps", exec_cfg.slippage_bps)), 4),
            "partial_fill_reduction": bool(getattr(pos, "entry_partial_reduction", False)),
        },
    }


def build_tp1_update(signal_id: str, ts=None) -> dict:
    """Phase 2 row when TP1 is hit (partial scale-out)."""
    return {
        "meta": {
            "signal_id": signal_id,
            "row_type": "update",
            "row_ts": _now_iso(),
            "version": SCHEMA_VERSION,
        },
        "lifecycle": {
            "state": "TP1_HIT",
            "state_ts": _iso(ts) if ts else _now_iso(),
        },
    }


def build_trailing_update(signal_id: str, ts=None) -> dict:
    """Phase 2 row when the trailing stop first ratchets."""
    return {
        "meta": {
            "signal_id": signal_id,
            "row_type": "update",
            "row_ts": _now_iso(),
            "version": SCHEMA_VERSION,
        },
        "lifecycle": {
            "state": "TRAILING",
            "state_ts": _iso(ts) if ts else _now_iso(),
        },
    }


def build_terminal_update(signal_id: str, pos: Position, trade: Trade) -> dict:
    """Phase 2 row for the terminal exit (position fully closed)."""
    exits = []
    for ef in pos.exits:
        exits.append({
            "ts": _iso(ef.ts),
            "price": ef.price,
            "qty": ef.qty,
            "reason": ef.reason,
            "fee": 0.0,  # per-exit fee not tracked; total in trade.fees
            "impact_bps": round(float(getattr(ef, "impact_bps", 0.0)), 4),
        })

    exit_qty = sum(e["qty"] for e in exits)
    avg_exit = sum(e["price"] * e["qty"] for e in exits) / exit_qty if exit_qty > 0 else 0.0
    # quantity-weighted average exit market impact (TCA)
    avg_exit_impact = (
        sum(e["impact_bps"] * e["qty"] for e in exits) / exit_qty if exit_qty > 0 else 0.0
    )

    return {
        "meta": {
            "signal_id": signal_id,
            "row_type": "update",
            "row_ts": _now_iso(),
            "version": SCHEMA_VERSION,
        },
        "lifecycle": {
            "state": "CLOSED",
            "state_ts": _iso(trade.exit_ts),
        },
        "execution": {
            "fill_ts": _iso(trade.entry_ts),
            "exits": exits,
            "exit_ts": _iso(trade.exit_ts),
            "avg_exit_price": round(avg_exit, 6),
            "pnl_gross": round(trade.pnl + trade.fees, 6),
            "pnl_net": round(trade.pnl, 6),
            "total_fees": round(trade.fees, 6),
            "r_multiple": round(trade.r_multiple, 4),
            "bars_held": trade.bars_held,
            "high_water": pos.high_water,
            "final_stop": pos.stop,
            "tp1_done": pos.tp1_done,
            "terminal_reason": trade.reason,
            "entry_impact_bps": round(float(getattr(pos, "entry_impact_bps", 0.0)), 4),
            "avg_exit_impact_bps": round(avg_exit_impact, 4),
        },
    }
