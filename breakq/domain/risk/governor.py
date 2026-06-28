"""Correlation-aware portfolio heat governor.

The dominant tail risk in a one-cluster universe (crypto majors) is *correlated
heat*.  N same-direction positions in assets that move together are not N
independent `risk_per_trade` bets but one ~N x bet that wins or loses as a
block.  When the cluster reverses -- a correlation crash -- the whole book stops
out at once.  Measured on 2021-2026 deep history, every catastrophic week of the
production combo was a full same-direction book (peak 4-5 correlated positions)
entering such a reversal at a ~0% win rate (e.g. 2022-07-25: 10 trades, 30% win,
-$7.6k, universe correlation 0.81).  On *average* correlated concurrency pays --
so the fix must cut the left tail without surrendering the correlated upside,
i.e. cap heat, not the raw position count.

Effective heat of a book with signed risk-fraction vector ``w`` and trailing
return-correlation matrix ``C`` is

        H = sqrt( w^T C w )

which equals the additive sum ``sum|w|`` when everything is perfectly correlated
in the same direction, shrinks toward ``sqrt(sum w^2)`` when uncorrelated, and
falls further when opposing directions hedge.  A new entry is admitted only if
the resulting ``H`` stays within ``max_portfolio_heat``.  All correlations use
bars strictly before the entry bar, so the gate is causal.

The heat cap controls *ex-ante* correlated exposure.  A correlation crash also
plays out *over time* as churn -- a same-direction cluster stops out and fresh
signals immediately refill it (the named weeks open ~10 trades).  A second,
independent control handles that: a rolling-window realized-loss circuit breaker
(``heat_brake_loss``).  When the book takes a fast synchronized hit -- realized
losses over the trailing ``heat_brake_lookback`` bars exceed the threshold --
NEW entries pause until the window rolls past the damage.  Unlike a
trailing-peak drawdown gate (which would block an entire bear market), it
triggers only on *fast* losses and releases on its own, and it is
direction-agnostic, so it catches both long dumps and short covers.  It uses
only realized PnL up to the current bar, so it is causal.

Both controls are disabled by default (``max_portfolio_heat == 0`` and
``heat_brake_loss == 0``) so existing configs, backtests and tests are
byte-for-byte unchanged.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

_MIN_ROWS = 5  # need at least this many return observations to trust a correlation


class PortfolioGovernor:
    def __init__(self, risk_cfg, frames: dict[str, pd.DataFrame]):
        self.cap = float(getattr(risk_cfg, "max_portfolio_heat", 0.0) or 0.0)
        self.lookback = int(getattr(risk_cfg, "corr_lookback", 30) or 30)
        self.floor = float(getattr(risk_cfg, "corr_floor", 0.0) or 0.0)
        self.risk_per_trade = float(risk_cfg.risk_per_trade)
        self.brake_loss = float(getattr(risk_cfg, "heat_brake_loss", 0.0) or 0.0)
        self.brake_lookback = int(getattr(risk_cfg, "heat_brake_lookback", 42) or 42)
        self.heat_on = self.cap > 0.0
        self.brake_on = self.brake_loss > 0.0
        self.enabled = self.heat_on or self.brake_on
        self._realized: list[tuple[int, float]] = []  # (exit bar index, pnl)
        if self.enabled:
            R = pd.DataFrame({s: f["close"].pct_change() for s, f in frames.items()})
            self._vals = R.to_numpy(dtype=float)
            self._cols = {s: j for j, s in enumerate(R.columns)}
            self._pos = {ts: i for i, ts in enumerate(R.index)}

    # ── correlation matrix over the trailing window ending strictly before i ──
    def _corr(self, i: int, syms: list[str]) -> np.ndarray:
        cols = [self._cols[s] for s in syms]
        lo = max(0, i - self.lookback)
        block = self._vals[lo:i][:, cols]
        block = block[np.isfinite(block).all(axis=1)]
        if block.shape[0] < _MIN_ROWS:
            C = np.ones((len(syms), len(syms)))  # too little data -> assume correlated
        else:
            with np.errstate(invalid="ignore"):
                C = np.corrcoef(block, rowvar=False)
            C = np.nan_to_num(np.atleast_2d(C), nan=1.0)  # constant column -> assume correlated
        if self.floor > 0.0:
            C = np.maximum(C, self.floor)
            np.fill_diagonal(C, 1.0)
        return C

    def effective_heat(self, syms: list[str], signs: list[int],
                       weights: list[float], i: int) -> float:
        """sqrt(w^T C w) for the signed risk-fraction vector w over `syms`."""
        C = self._corr(i, syms)
        w = np.asarray(weights, dtype=float) * np.asarray(signs, dtype=float)
        h2 = float(w @ C @ w)
        return float(np.sqrt(max(h2, 0.0)))

    def record_exit(self, ts, pnl: float) -> None:
        """Register a realized trade exit so the circuit breaker can see fast
        synchronized losses.  No-op unless the breaker is enabled."""
        if not self.brake_on:
            return
        i = self._pos.get(pd.Timestamp(ts))
        if i is not None:
            self._realized.append((i, float(pnl)))

    def _trailing_loss(self, i: int) -> float:
        """Net realized PnL over [i - brake_lookback, i] (negative = a loss)."""
        lo = i - self.brake_lookback
        return sum(p for (j, p) in self._realized if lo <= j <= i)

    def allow(self, sig, ts, positions: dict, equity: float,
              scale: float = 1.0) -> tuple[bool, str]:
        """Admit `sig` only if it keeps effective heat within the cap AND the
        portfolio is not inside a fast synchronized drawdown.

        *scale* (default 1.0 => unchanged) is the floor-throttle's de-risking
        factor: it shrinks BOTH the heat cap and the candidate's own risk weight,
        so as a fresh account nears the loss-from-initial floor it admits fewer /
        smaller concurrent positions in lockstep with the throttled sizing."""
        if not self.enabled:
            return True, ""
        i = self._pos.get(pd.Timestamp(ts))
        if i is None or equity <= 0:
            return True, ""
        if self.brake_on:
            loss = self._trailing_loss(i)
            if loss < -self.brake_loss * equity:
                return False, f"heat_brake:{loss/equity:.3f}"
        if self.heat_on:
            cap = self.cap * scale
            syms = list(positions.keys()) + [sig.symbol]
            signs = [positions[s].sign for s in positions] + [sig.sign]
            weights = [positions[s].initial_qty * positions[s].risk_per_unit / equity
                       for s in positions]
            weights.append(self.risk_per_trade * scale)
            h = self.effective_heat(syms, signs, weights, i)
            if h > cap + 1e-12:
                return False, f"portfolio_heat:{h:.4f}>{cap:.4f}"
        return True, ""
