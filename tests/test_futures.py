"""Tests for the perpetual-futures / margin execution model.

These cover the four mechanics that distinguish the futures simulator from the
legacy spot path:
  1. symmetric margin sizing (the fix for the free-short leak),
  2. wallet/equity margin accounting (entries reserve margin, don't spend
     notional),
  3. perpetual funding accrual (correct sign + folded into trade PnL),
  4. maintenance-margin liquidation that bounds a loss at ~the posted margin,
plus the end-to-end accounting identity ``final_equity = initial + Σ pnl`` with
funding switched on.
"""
import math

import pandas as pd
import pytest

from breakq.shared.config import (
    EngineConfig,
    ExecutionConfig,
    FuturesConfig,
    RiskConfig,
)
from breakq.domain.execution import BarView, ExecutionSimulator, Portfolio
from breakq.domain.models import Signal

T0 = pd.Timestamp("2024-01-01 00:00", tz="UTC")
T8 = pd.Timestamp("2024-01-01 08:00", tz="UTC")  # one 8h funding interval later


def _bar(ts, o, h, l, c, atr=2.0, vol=1e9):
    return BarView(ts=ts, open=o, high=h, low=l, close=c, volume=vol, atr=atr)


def _fut(**over):
    base = dict(enabled=True, leverage=3.0, maintenance_margin_rate=0.005,
               funding_rate=0.0, funding_interval_hours=8.0,
               liquidation_fee_rate=0.0)
    base.update(over)
    return FuturesConfig(**base)


def _sim(fut, *, slippage_bps=0.0, commission_bps=0.0, risk=None):
    ex = ExecutionConfig(slippage_bps=slippage_bps, commission_bps=commission_bps, futures=fut)
    return ExecutionSimulator(ex, risk or RiskConfig())


def _sig(direction, entry=100.0, stop=None, targets=None, atr=2.0):
    s = 1 if direction == "long" else -1
    stop = stop if stop is not None else entry - s * 5.0
    targets = targets if targets is not None else tuple(entry + s * r * 5.0 for r in (1, 2, 3))
    return Signal(ts=T0, symbol="T", timeframe="4h", strategy="x", direction=direction,
                  entry=entry, stop=stop, targets=targets, atr=atr, score=80.0, grade="A")


# ── 1 + 2: margin accounting + symmetric sizing (the bug fix) ────────────────

def test_short_reserves_margin_not_credits_cash():
    """A futures short must NOT credit the wallet with the notional (the legacy
    spot bug); only margin is reserved."""
    fut = _fut(leverage=2.0)
    pf = Portfolio(1000.0, tf_seconds=14400, futures=fut)
    pos = pf.open_position(symbol="T", direction="short", qty=4.0, fill_price=100.0,
                           ts=T0, stop=105.0, targets=[95.0], atr=2.0, strategy="x",
                           score=70.0, fee=0.0)
    # wallet unchanged (no notional credit, no fee)
    assert pf.cash == pytest.approx(1000.0)
    # margin reserved = notional / leverage = 4*100/2 = 200
    assert pos.initial_margin == pytest.approx(200.0)
    assert pf.used_margin() == pytest.approx(200.0)
    assert pf.available_margin(pf.equity()) == pytest.approx(800.0)
    # equity = wallet + unrealized (0 at entry)
    assert pf.equity({"T": 100.0}) == pytest.approx(1000.0)
    # a +1 move against the short loses qty*1 = 4
    assert pf.equity({"T": 101.0}) == pytest.approx(996.0)


def test_margin_cap_is_symmetric_long_vs_short():
    """Long and short with identical params get the identical margin-capped
    qty — proving shorts no longer mint free notional."""
    fut = _fut(leverage=2.0)
    # risk wide-open so the margin cap (not risk/notional) is the binding limit
    risk = RiskConfig(risk_per_trade=10.0, max_position_pct=100.0, min_score=0.0)
    sim = _sim(fut, risk=risk)
    equity = 1000.0
    fill = 100.0  # no slippage

    pf_l = Portfolio(equity, tf_seconds=14400, futures=fut)
    long_pos = sim.open_from_signal(pf_l, _sig("long", entry=100.0, stop=99.0),
                                    ref_price=100.0, ts=T0, equity=equity)
    pf_s = Portfolio(equity, tf_seconds=14400, futures=fut)
    short_pos = sim.open_from_signal(pf_s, _sig("short", entry=100.0, stop=101.0),
                                     ref_price=100.0, ts=T0, equity=equity)

    assert long_pos is not None and short_pos is not None
    # both capped at available_margin * leverage / fill = 1000*2/100 = 20
    assert long_pos.qty == pytest.approx(20.0)
    assert short_pos.qty == pytest.approx(20.0)


def test_margin_exhaustion_blocks_new_entry_both_directions():
    """Once margin is fully reserved, a further entry is rejected (qty 0) — the
    portfolio cannot over-lever via either leg."""
    fut = _fut(leverage=1.0)
    risk = RiskConfig(risk_per_trade=10.0, max_position_pct=100.0, min_score=0.0)
    sim = _sim(fut, risk=risk)
    pf = Portfolio(1000.0, tf_seconds=14400, futures=fut)
    # first short consumes all margin at 1x (notional == equity)
    first = sim.open_from_signal(pf, _sig("short", 100.0, 101.0), 100.0, T0, pf.equity({"T": 100.0}))
    assert first is not None
    assert pf.available_margin(pf.equity({"T": 100.0})) == pytest.approx(0.0, abs=1e-6)
    # a second symbol now cannot be opened — no free collateral
    sig2 = Signal(ts=T0, symbol="U", timeframe="4h", strategy="x", direction="short",
                  entry=100.0, stop=101.0, targets=(95.0,), atr=2.0, score=80.0, grade="A")
    assert sim.open_from_signal(pf, sig2, 100.0, T0, pf.equity({"T": 100.0, "U": 100.0})) is None


# ── 3: perpetual funding ─────────────────────────────────────────────────────

def test_funding_sign_long_pays_short_receives():
    rate = 0.01  # 1% per interval (exaggerated for a clean assertion)
    fut = _fut(funding_rate=rate)
    sim = _sim(fut)

    # long pays funding => funding_paid > 0, wallet drops
    pf = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    long_pos = pf.open_position(symbol="T", direction="long", qty=10.0, fill_price=100.0,
                                ts=T0, stop=80.0, targets=[200.0], atr=2.0, strategy="x",
                                score=70.0, fee=0.0)
    sim.accrue_funding(pf, long_pos, _bar(T8, 100.0, 100.0, 100.0, 100.0))
    assert long_pos.funding_paid == pytest.approx(rate * 10 * 100)   # +10
    assert pf.cash == pytest.approx(100_000.0 - 10.0)

    # short receives funding => funding_paid < 0, wallet rises
    pf2 = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    short_pos = pf2.open_position(symbol="T", direction="short", qty=10.0, fill_price=100.0,
                                  ts=T0, stop=120.0, targets=[50.0], atr=2.0, strategy="x",
                                  score=70.0, fee=0.0)
    sim.accrue_funding(pf2, short_pos, _bar(T8, 100.0, 100.0, 100.0, 100.0))
    assert short_pos.funding_paid == pytest.approx(-rate * 10 * 100)  # -10
    assert pf2.cash == pytest.approx(100_000.0 + 10.0)


def test_funding_only_charged_on_whole_intervals():
    fut = _fut(funding_rate=0.01)
    sim = _sim(fut)
    pf = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    pos = pf.open_position(symbol="T", direction="long", qty=10.0, fill_price=100.0,
                           ts=T0, stop=80.0, targets=[200.0], atr=2.0, strategy="x",
                           score=70.0, fee=0.0)
    # 4h < one 8h interval => no funding yet
    t4 = pd.Timestamp("2024-01-01 04:00", tz="UTC")
    assert sim.accrue_funding(pf, pos, _bar(t4, 100, 100, 100, 100)) == pytest.approx(0.0)
    assert pos.funding_paid == pytest.approx(0.0)


def test_funding_folds_into_trade_pnl():
    """Funding paid during the hold is part of the closed trade's net PnL."""
    fut = _fut(funding_rate=0.01)
    sim = _sim(fut)
    pf = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    pos = pf.open_position(symbol="T", direction="long", qty=10.0, fill_price=100.0,
                           ts=T0, stop=80.0, targets=[300.0], atr=2.0, strategy="x",
                           score=70.0, fee=0.0)
    # accrue one interval of funding, then close flat at 100
    sim.accrue_funding(pf, pos, _bar(T8, 100, 100, 100, 100))
    trade = pf.close_partial(pos, pos.qty, 100.0, 0.0, T8, "manual")
    assert trade is not None
    assert trade.funding == pytest.approx(10.0)
    assert trade.pnl == pytest.approx(-10.0)   # flat price, lost only the funding
    # wallet identity
    assert pf.equity() == pytest.approx(100_000.0 - 10.0)


# ── 3b: CFD overnight swap (symmetric financing, MT5 convention) ─────────────

def test_swap_symmetric_both_sides_pay():
    """swap_annual_pct=-36 => 0.1% of notional per day, charged to BOTH legs
    (unlike funding's antisymmetric longs-pay-shorts-receive)."""
    fut = _fut(swap_annual_pct=-36.0)
    sim = _sim(fut)
    t1d = pd.Timestamp("2024-01-02 00:00", tz="UTC")

    pf = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    long_pos = pf.open_position(symbol="T", direction="long", qty=10.0, fill_price=100.0,
                                ts=T0, stop=80.0, targets=[200.0], atr=2.0, strategy="x",
                                score=70.0, fee=0.0)
    sim.accrue_swap(pf, long_pos, _bar(t1d, 100.0, 100.0, 100.0, 100.0))
    assert long_pos.funding_paid == pytest.approx(0.001 * 10 * 100)   # +1, long PAYS
    assert pf.cash == pytest.approx(100_000.0 - 1.0)

    pf2 = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    short_pos = pf2.open_position(symbol="T", direction="short", qty=10.0, fill_price=100.0,
                                  ts=T0, stop=120.0, targets=[50.0], atr=2.0, strategy="x",
                                  score=70.0, fee=0.0)
    sim.accrue_swap(pf2, short_pos, _bar(t1d, 100.0, 100.0, 100.0, 100.0))
    assert short_pos.funding_paid == pytest.approx(0.001 * 10 * 100)  # +1, short PAYS TOO
    assert pf2.cash == pytest.approx(100_000.0 - 1.0)


def test_swap_whole_days_only_and_folds_into_trade_pnl():
    fut = _fut(swap_annual_pct=-36.0)
    sim = _sim(fut)
    pf = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    pos = pf.open_position(symbol="T", direction="long", qty=10.0, fill_price=100.0,
                           ts=T0, stop=80.0, targets=[300.0], atr=2.0, strategy="x",
                           score=70.0, fee=0.0)
    # 8h < one 24h rollover => nothing charged yet
    assert sim.accrue_swap(pf, pos, _bar(T8, 100, 100, 100, 100)) == pytest.approx(0.0)
    # 2 whole days later: both days settle at once, and the cost folds into the
    # closed trade's net PnL exactly like funding
    t2d = pd.Timestamp("2024-01-03 00:00", tz="UTC")
    assert sim.accrue_swap(pf, pos, _bar(t2d, 100, 100, 100, 100)) == pytest.approx(2.0)
    trade = pf.close_partial(pos, pos.qty, 100.0, 0.0, t2d, "manual")
    assert trade is not None
    assert trade.funding == pytest.approx(2.0)
    assert trade.pnl == pytest.approx(-2.0)       # flat price, lost only the swap
    assert pf.equity() == pytest.approx(100_000.0 - 2.0)


def test_swap_default_off_is_legacy():
    fut = _fut()   # swap_annual_pct defaults to 0.0
    sim = _sim(fut)
    pf = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    pos = pf.open_position(symbol="T", direction="long", qty=10.0, fill_price=100.0,
                           ts=T0, stop=80.0, targets=[200.0], atr=2.0, strategy="x",
                           score=70.0, fee=0.0)
    week = pd.Timestamp("2024-01-08 00:00", tz="UTC")
    assert sim.accrue_swap(pf, pos, _bar(week, 100, 100, 100, 100)) == pytest.approx(0.0)
    assert pos.funding_paid == pytest.approx(0.0)
    assert pf.cash == pytest.approx(100_000.0)


# ── 4: liquidation bounds the loss at ~margin ────────────────────────────────

def test_liquidation_triggers_and_bounds_loss():
    fut = _fut(leverage=20.0, maintenance_margin_rate=0.005, liquidation_fee_rate=0.0125)
    sim = _sim(fut)
    pf = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    # wide stop (80) so the liq level (~95.5) is closer to entry than the stop
    pos = pf.open_position(symbol="T", direction="long", qty=100.0, fill_price=100.0,
                           ts=T0, stop=80.0, targets=[300.0], atr=2.0, strategy="x",
                           score=70.0, fee=0.0)
    margin = pos.initial_margin  # 100*100/20 = 500
    assert pos.liq_price == pytest.approx(100 * (1 - 1 / 20) / (1 - 0.005))
    # a bar that dips through the liq level but NOT to the stop
    trades = sim.manage_bar(pf, pos, _bar(T8, 99.0, 99.0, 95.0, 96.0))
    assert len(trades) == 1
    assert trades[0].reason == "liquidation"
    loss = -trades[0].pnl
    # loss is bounded near the posted margin (not unbounded): ~0.9–1.6x margin
    assert 0.8 * margin <= loss <= 1.7 * margin


def test_stop_fills_before_liquidation_when_closer():
    """When the protective stop is closer than the liq level, the stop wins and
    there is no liquidation (low leverage => liq far away)."""
    fut = _fut(leverage=3.0)
    sim = _sim(fut)
    pf = Portfolio(100_000.0, tf_seconds=14400, futures=fut)
    pos = pf.open_position(symbol="T", direction="long", qty=10.0, fill_price=100.0,
                           ts=T0, stop=95.0, targets=[130.0], atr=2.0, strategy="x",
                           score=70.0, fee=0.0)
    # liq ~ 67; stop 95 is far closer. A dip to 94 hits the stop, not liq.
    trades = sim.manage_bar(pf, pos, _bar(T8, 99.0, 99.0, 94.0, 94.5))
    assert len(trades) == 1
    assert trades[0].reason == "stop"


# ── 5: end-to-end accounting identity with funding on ────────────────────────

def test_backtest_identity_holds_with_futures_and_funding():
    from breakq.application.backtest import Backtester
    from breakq.infrastructure.data import SyntheticProvider
    from breakq.domain.signals import DonchianBreakout

    syms = ["ALPHA", "BETA", "GAMMA"]
    provider = SyntheticProvider(seed=11)
    data = {s: provider.fetch_ohlcv(s, "4h", limit=2200) for s in syms}
    cfg = EngineConfig()
    cfg.risk.min_score = 40.0
    cfg.execution.futures = _fut(leverage=3.0, funding_rate=0.0005)
    result = Backtester([DonchianBreakout()], cfg, calendar="crypto").run(data, "4h")

    assert len(result.trades) >= 1
    total_pnl = sum(t.pnl for t in result.trades)
    assert result.equity.iloc[-1] == pytest.approx(
        cfg.backtest.initial_equity + total_pnl, rel=1e-9
    )
    # some funding actually changed hands
    assert any(abs(t.funding) > 0 for t in result.trades)
