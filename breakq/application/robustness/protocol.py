"""Shared protocol-level helpers for the robustness orchestrators.

Both the QSIM matrix and the WFO-CV protocol snapshot their baseline backtest the
same way — a fixed set of headline metrics plus the universe counters — so the
``_BASELINE_KEYS`` tuple and the :func:`baseline_snapshot` helper live here as the
single source of truth.  The per-protocol ``*Report`` dataclasses keep their own
``schema`` strings and key sets (which must stay byte-identical for downstream
consumers), so they are intentionally left where they are.
"""
from __future__ import annotations

# Headline baseline metrics snapshotted by every protocol report (order-stable).
_BASELINE_KEYS = (
    "trades", "sharpe", "sortino", "profit_factor", "total_return",
    "max_drawdown", "calmar", "win_rate", "avg_r", "cagr",
)


def baseline_snapshot(baseline) -> dict:
    """Compact baseline view: the present headline metrics + universe counters."""
    out = {k: baseline.metrics.get(k) for k in _BASELINE_KEYS if k in baseline.metrics}
    out["n_symbols"] = baseline.n_symbols
    out["n_bars"] = baseline.n_bars
    out["n_trades"] = baseline.n_trades
    return out


# Back-compat alias: the protocols imported the helper under this name.
_baseline_snapshot = baseline_snapshot
