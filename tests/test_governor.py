"""Tests for the correlation-aware portfolio heat governor."""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from breakq.shared.config import RiskConfig
from breakq.domain.risk import PortfolioGovernor


def make_frames(rets: dict, n: int = 300):
    """Build OHLCV frames whose close.pct_change() reproduces `rets`."""
    idx = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    frames = {}
    for sym, r in rets.items():
        r = np.asarray(r, dtype=float)
        close = 100.0 * np.cumprod(1.0 + r)
        frames[sym] = pd.DataFrame(
            {"open": close, "high": close, "low": close, "close": close, "volume": 1.0},
            index=idx,
        )
    return frames, idx


def pos(direction, risk_frac=0.01, equity=100_000.0):
    """A position stub exposing the three fields the governor reads."""
    sign = 1 if direction == "long" else -1
    return SimpleNamespace(sign=sign, initial_qty=1.0, risk_per_unit=risk_frac * equity)


def sig(symbol, direction):
    return SimpleNamespace(symbol=symbol, sign=1 if direction == "long" else -1)


def _rng_rets(n, seed):
    return np.random.default_rng(seed).normal(0.0, 0.01, n)


# ── inert by default ────────────────────────────────────────────────────────
def test_governor_inert_by_default():
    frames, idx = make_frames({"AAA": _rng_rets(300, 1)})
    g = PortfolioGovernor(RiskConfig(), frames)  # no heat cap, no brake
    assert g.enabled is False
    ok, reason = g.allow(sig("AAA", "long"), idx[200], {}, 100_000.0)
    assert ok and reason == ""


# ── effective heat = sqrt(w'Cw) reflects correlation ────────────────────────
def test_heat_additive_when_correlated():
    r = _rng_rets(300, 2)
    frames, _ = make_frames({"AAA": r, "BBB": r})  # identical -> corr +1
    g = PortfolioGovernor(RiskConfig(max_portfolio_heat=0.1, corr_lookback=50), frames)
    h = g.effective_heat(["AAA", "BBB"], [1, 1], [0.01, 0.01], 200)
    assert h == pytest.approx(0.02, abs=1e-3)  # fully additive


def test_heat_diversified_when_uncorrelated():
    frames, _ = make_frames({"AAA": _rng_rets(300, 3), "CCC": _rng_rets(300, 99)})
    g = PortfolioGovernor(RiskConfig(max_portfolio_heat=0.1, corr_lookback=50), frames)
    h = g.effective_heat(["AAA", "CCC"], [1, 1], [0.01, 0.01], 200)
    assert h < 0.018  # below additive 0.02; ~sqrt(2)*0.01 for zero correlation


def test_heat_hedges_when_opposite_direction():
    r = _rng_rets(300, 4)
    frames, _ = make_frames({"AAA": r, "BBB": r})  # corr +1
    g = PortfolioGovernor(RiskConfig(max_portfolio_heat=0.1, corr_lookback=50), frames)
    same = g.effective_heat(["AAA", "BBB"], [1, 1], [0.01, 0.01], 200)
    hedge = g.effective_heat(["AAA", "BBB"], [1, -1], [0.01, 0.01], 200)
    assert hedge < same and hedge == pytest.approx(0.0, abs=1e-3)


# ── the cap blocks a correlated cluster, admits a diversifier ───────────────
def test_cap_blocks_correlated_admits_uncorrelated():
    r = _rng_rets(300, 5)
    frames, idx = make_frames({"AAA": r, "BBB": r, "CCC": _rng_rets(300, 77)})
    cfg = RiskConfig(max_portfolio_heat=0.015, corr_lookback=50, risk_per_trade=0.01)
    g = PortfolioGovernor(cfg, frames)
    book = {"AAA": pos("long")}
    blocked, why = g.allow(sig("BBB", "long"), idx[200], book, 100_000.0)
    admitted, _ = g.allow(sig("CCC", "long"), idx[200], book, 100_000.0)
    assert blocked is False and why.startswith("portfolio_heat")
    assert admitted is True


def test_first_position_always_admitted():
    frames, idx = make_frames({"AAA": _rng_rets(300, 6)})
    cfg = RiskConfig(max_portfolio_heat=0.005, corr_lookback=50, risk_per_trade=0.01)
    g = PortfolioGovernor(cfg, frames)
    # an empty book + one 1% candidate is heat 0.01 > cap 0.005, yet a lone
    # position should never be blocked by a cap >= risk_per_trade in practice;
    # here cap < risk_per_trade so it *is* blocked -- documents that the cap must
    # be >= risk_per_trade to admit singletons.
    ok, _ = g.allow(sig("AAA", "long"), idx[200], {}, 100_000.0)
    assert ok is False  # cap below one trade's risk blocks everything (by design)
    g2 = PortfolioGovernor(RiskConfig(max_portfolio_heat=0.02, corr_lookback=50), frames)
    ok2, _ = g2.allow(sig("AAA", "long"), idx[200], {}, 100_000.0)
    assert ok2 is True


# ── rolling realized-loss circuit breaker ───────────────────────────────────
def test_brake_triggers_on_fast_loss_then_releases():
    frames, idx = make_frames({"AAA": _rng_rets(300, 7)})
    cfg = RiskConfig(max_portfolio_heat=0.0, heat_brake_loss=0.03, heat_brake_lookback=42)
    g = PortfolioGovernor(cfg, frames)
    assert g.enabled and g.brake_on
    g.record_exit(idx[100], -4000.0)  # 4% loss > 3% of 100k
    blocked, why = g.allow(sig("AAA", "long"), idx[120], {}, 100_000.0)
    assert blocked is False and why.startswith("heat_brake")
    # once the loss falls outside the lookback window, entries resume
    released, _ = g.allow(sig("AAA", "long"), idx[160], {}, 100_000.0)
    assert released is True


def test_brake_ignores_small_loss():
    frames, idx = make_frames({"AAA": _rng_rets(300, 8)})
    cfg = RiskConfig(max_portfolio_heat=0.0, heat_brake_loss=0.03, heat_brake_lookback=42)
    g = PortfolioGovernor(cfg, frames)
    g.record_exit(idx[100], -1000.0)  # 1% loss < 3% threshold
    ok, _ = g.allow(sig("AAA", "long"), idx[120], {}, 100_000.0)
    assert ok is True


# ── causality: correlation uses only past bars ──────────────────────────────
def test_governor_is_causal():
    r = _rng_rets(300, 9)
    frames, idx = make_frames({"AAA": r, "BBB": r})
    cfg = RiskConfig(max_portfolio_heat=0.015, corr_lookback=50, risk_per_trade=0.01)
    g1 = PortfolioGovernor(cfg, frames)
    book = {"AAA": pos("long")}
    d1, _ = g1.allow(sig("BBB", "long"), idx[200], book, 100_000.0)

    # scramble every bar AFTER the entry; the decision must not change
    scrambled = {s: f.copy() for s, f in frames.items()}
    rng = np.random.default_rng(123)
    for s, f in scrambled.items():
        f.iloc[201:, f.columns.get_loc("close")] *= 1.0 + rng.uniform(0.1, 0.5, len(f) - 201)
    g2 = PortfolioGovernor(cfg, scrambled)
    d2, _ = g2.allow(sig("BBB", "long"), idx[200], book, 100_000.0)
    assert d1 == d2 is False
