"""Tests for the FTMO-style mechanical loss guard (``risk.daily_brake``).

The guard is a tail backstop that flattens the book and halts new entries before
a daily or static loss line is touched.  It must be:

  * OFF by default and byte-for-byte inert when its thresholds are never reached;
  * able to STOP the run on a static-floor breach and bound the realized
    loss-from-initial near the floor (+ at most one bar's overshoot);
  * able to HALT new entries for the rest of a UTC day on an intraday breach;
  * accounting-consistent (``final = initial + Σ pnl`` — flatten exits are
    ordinary trades) and deterministic (decisions read only the marked bar, so
    the no-lookahead invariant is preserved).

seed 23 @ risk 0.08 is a reliable adverse scenario: the unguarded book draws
down ~-21% (min equity ~78,637), so an 8% static floor is genuinely breached.
"""
import pytest

from breakq.application.backtest import Backtester
from breakq.shared.config import EngineConfig
from breakq.infrastructure.data import SyntheticProvider
from breakq.domain.signals import DonchianBreakout

SYMBOLS = ["ALPHA", "BETA", "GAMMA"]


def _run(*, seed=23, bars=2200, risk=0.08, min_score=40.0, brake=None):
    prov = SyntheticProvider(seed=seed)
    data = {s: prov.fetch_ohlcv(s, "1h", limit=bars) for s in SYMBOLS}
    cfg = EngineConfig()
    cfg.risk.min_score = min_score
    cfg.risk.risk_per_trade = risk
    cfg.risk.max_open_positions = 3
    if brake is not None:
        cfg.risk.daily_brake.enabled = True
        for k, v in brake.items():
            setattr(cfg.risk.daily_brake, k, v)
    return Backtester([DonchianBreakout()], cfg, calendar="crypto").run(data, "1h")


def test_brake_off_by_default():
    cfg = EngineConfig()
    assert cfg.risk.daily_brake.enabled is False
    res = _run()
    assert "daily_brake_enabled" not in res.metrics


def test_unreachable_thresholds_are_inert():
    """Enabling the brake with thresholds the run never hits reproduces the
    unguarded run bit-for-bit (the default execution path is untouched)."""
    base = _run()
    guarded = _run(brake={"daily_halt_loss": 0.99, "static_floor_loss": 0.99})
    assert guarded.metrics["daily_brake_enabled"] is True
    assert guarded.metrics["daily_brake_halt_days"] == 0
    assert guarded.metrics["daily_brake_stopped"] is False
    assert guarded.equity.iloc[-1] == pytest.approx(base.equity.iloc[-1])
    assert len(guarded.trades) == len(base.trades)
    # whole curve identical
    assert (guarded.equity.values == base.equity.values).all()


def test_static_floor_stops_and_bounds_loss():
    base = _run()
    init = base.equity.iloc[0]
    base_min = base.equity.min()
    # sanity: the unguarded scenario genuinely breaches an 8% floor
    assert (init - base_min) / init > 0.10

    floor = 0.08
    g = _run(brake={"static_floor_loss": floor})
    assert g.metrics["daily_brake_stopped"] is True

    g_min = g.equity.min()
    # the brake cut the loss vs the unguarded run ...
    assert g_min > base_min
    # ... and bounded loss-from-initial near the floor (one-bar overshoot + costs)
    loss_from_init = (init - g_min) / init
    assert floor <= loss_from_init < 0.12

    # once the static floor stops the run, no NEW position may open afterwards
    stop_ts = g.equity.index[(g.equity <= init * (1.0 - floor)).values.argmax()]
    assert all(t.entry_ts <= stop_ts for t in g.trades)
    # equity is flat (book closed) from the stop onward
    after = g.equity.loc[g.equity.index > stop_ts]
    if len(after):
        assert after.nunique() == 1


def test_daily_halt_fires_and_is_recorded():
    g = _run(brake={"daily_halt_loss": 0.03})
    assert g.metrics["daily_brake_enabled"] is True
    assert g.metrics["daily_brake_halt_days"] >= 1
    # a daily halt is not a permanent stop
    assert g.metrics["daily_brake_stopped"] is False


@pytest.mark.parametrize("brake", [
    {"static_floor_loss": 0.08},
    {"daily_halt_loss": 0.03},
    {"daily_halt_loss": 0.03, "static_floor_loss": 0.08},
])
def test_accounting_identity_holds_with_brake(brake):
    """Flatten/halt exits are ordinary trades, so the identity is preserved."""
    g = _run(brake=brake)
    total_pnl = sum(t.pnl for t in g.trades)
    assert g.equity.iloc[-1] == pytest.approx(g.equity.iloc[0] + total_pnl, rel=1e-9)


def test_brake_is_deterministic():
    """Decisions read only the marked bar (no hidden/forward state)."""
    a = _run(brake={"daily_halt_loss": 0.03, "static_floor_loss": 0.08})
    b = _run(brake={"daily_halt_loss": 0.03, "static_floor_loss": 0.08})
    assert a.equity.iloc[-1] == b.equity.iloc[-1]
    assert len(a.trades) == len(b.trades)
    assert a.metrics["daily_brake_halt_days"] == b.metrics["daily_brake_halt_days"]


# ── responsive floor throttle ────────────────────────────────────────────────

def test_throttle_off_is_inert():
    """throttle_enabled defaults off; enabling it with an unreachable start band
    leaves the unguarded run bit-for-bit unchanged."""
    base = _run()
    cfg = EngineConfig()
    assert cfg.risk.daily_brake.throttle_enabled is False
    guarded = _run(brake={"throttle_enabled": True, "throttle_start_loss": 0.99,
                          "throttle_floor_loss": 1.0, "throttle_min_scale": 0.1})
    assert (guarded.equity.values == base.equity.values).all()
    assert len(guarded.trades) == len(base.trades)


def test_throttle_shrinks_the_drawdown_and_survives():
    """seed 23 @ risk 0.08 draws ~-21% from initial unguarded.  The responsive
    throttle (de-risk from -3% down to 10% size at -10%) must make the worst
    loss-from-initial SHALLOWER, and — unlike the blunt static floor — leave the
    account alive (not permanently stopped) so it can recover."""
    base = _run()
    init = base.equity.iloc[0]
    base_loss = (init - base.equity.min()) / init
    assert base_loss > 0.15  # the unguarded scenario is genuinely deep

    g = _run(brake={
        "throttle_enabled": True, "throttle_start_loss": 0.03,
        "throttle_floor_loss": 0.10, "throttle_min_scale": 0.10,
        # a deep backstop the throttle should keep us away from
        "static_floor_loss": 0.13,
    })
    g_loss = (init - g.equity.min()) / init
    # the throttle meaningfully cut the worst loss-from-initial ...
    assert g_loss < base_loss - 0.03
    # ... and the account was NOT permanently killed (it kept trading)
    assert g.metrics["daily_brake_stopped"] is False
    # accounting identity still holds with throttled sizing
    assert g.equity.iloc[-1] == pytest.approx(
        g.equity.iloc[0] + sum(t.pnl for t in g.trades), rel=1e-9)


def test_throttle_reduces_position_sizes_when_underwater():
    """With the throttle active and the account underwater, opened positions are
    smaller than the unthrottled equivalents (the de-risking is real)."""
    base = _run()
    g = _run(brake={
        "throttle_enabled": True, "throttle_start_loss": 0.0,  # throttle always biting
        "throttle_floor_loss": 0.20, "throttle_min_scale": 0.10,
        "static_floor_loss": 0.30,
    })
    # same signals, but throttled qty <= unthrottled qty on average
    base_notional = sum(t.qty * t.entry_price for t in base.trades) / max(len(base.trades), 1)
    g_notional = sum(t.qty * t.entry_price for t in g.trades) / max(len(g.trades), 1)
    assert g_notional < base_notional
