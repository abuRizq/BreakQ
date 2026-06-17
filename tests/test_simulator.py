import pandas as pd
import pytest

from breakq.shared.config import ExecutionConfig, RiskConfig
from breakq.domain.execution import BarView, ExecutionSimulator, Portfolio

T0 = pd.Timestamp("2024-01-01", tz="UTC")
T1 = pd.Timestamp("2024-01-01 01:00", tz="UTC")
T2 = pd.Timestamp("2024-01-01 02:00", tz="UTC")


def _bar(ts, o, h, l, c, atr=2.0):
    return BarView(ts=ts, open=o, high=h, low=l, close=c, volume=1000.0, atr=atr)


def _frictionless_sim(**overrides) -> ExecutionSimulator:
    ex = ExecutionConfig(slippage_bps=0.0, commission_bps=0.0, **overrides)
    return ExecutionSimulator(ex, RiskConfig())


def _open_long(pf, qty=10.0, entry=100.0, stop=95.0, targets=(105.0, 110.0, 115.0)):
    return pf.open_position(
        symbol="T", direction="long", qty=qty, fill_price=entry, ts=T0,
        stop=stop, targets=list(targets), atr=2.5, strategy="x", score=70.0, fee=0.0,
    )


def test_tp1_scaleout_and_breakeven():
    pf = Portfolio(100_000.0, tf_seconds=3600)
    sim = _frictionless_sim()
    pos = _open_long(pf)
    trades = sim.manage_bar(pf, pos, _bar(T1, 100.0, 105.5, 99.0, 104.0))
    assert trades == []
    assert pos.tp1_done
    assert pos.qty == 5.0
    assert pos.stop == 100.0  # moved to breakeven
    # stop out remainder at breakeven
    trades = sim.manage_bar(pf, pos, _bar(T2, 103.0, 103.5, 99.5, 100.5))
    assert len(trades) == 1
    t = trades[0]
    assert t.reason == "stop"
    assert t.pnl == pytest.approx(5 * 5.0 + 5 * 0.0)  # +25 from the TP1 half
    assert t.r_multiple == pytest.approx(25.0 / (10 * 5.0))
    assert pf.equity({}) == pytest.approx(100_000.0 + 25.0)


def test_stop_beats_target_when_both_touched():
    pf = Portfolio(100_000.0, tf_seconds=3600)
    sim = _frictionless_sim()
    pos = _open_long(pf)
    trades = sim.manage_bar(pf, pos, _bar(T1, 100.0, 106.0, 94.0, 95.5))
    assert len(trades) == 1
    assert trades[0].reason == "stop"
    assert trades[0].pnl == pytest.approx(10 * (95.0 - 100.0))
    assert trades[0].r_multiple == pytest.approx(-1.0)


def test_gap_through_stop_fills_at_open():
    pf = Portfolio(100_000.0, tf_seconds=3600)
    sim = _frictionless_sim()
    pos = _open_long(pf)
    trades = sim.manage_bar(pf, pos, _bar(T1, 92.0, 93.0, 91.0, 92.5))
    assert trades[0].reason == "stop_gap"
    assert trades[0].pnl == pytest.approx(10 * (92.0 - 100.0))
    assert trades[0].r_multiple == pytest.approx(-1.6)


def test_trailing_stop_ratchets_up_never_down():
    pf = Portfolio(100_000.0, tf_seconds=3600)
    sim = _frictionless_sim(trail_from_entry=True, trail_atr_mult=1.0)
    pos = _open_long(pf)
    sim.manage_bar(pf, pos, _bar(T1, 100.0, 104.5, 99.5, 104.0, atr=2.0))
    assert pos.stop == pytest.approx(102.0)  # 104 - 1*ATR(2)
    sim.manage_bar(pf, pos, _bar(T2, 104.0, 104.2, 102.5, 103.0, atr=2.0))
    assert pos.stop == pytest.approx(102.0)  # close fell; trail must not loosen


def test_short_side_symmetric():
    pf = Portfolio(100_000.0, tf_seconds=3600)
    sim = _frictionless_sim()
    pos = pf.open_position(
        symbol="T", direction="short", qty=10.0, fill_price=100.0, ts=T0,
        stop=105.0, targets=[95.0, 90.0, 85.0], atr=2.5, strategy="x", score=70.0, fee=0.0,
    )
    trades = sim.manage_bar(pf, pos, _bar(T1, 100.0, 101.0, 94.5, 95.5))
    assert trades == []  # TP1 partial only
    assert pos.tp1_done and pos.qty == 5.0 and pos.stop == 100.0
    trades = sim.manage_bar(pf, pos, _bar(T2, 99.0, 100.5, 98.0, 100.2))
    assert trades[0].pnl == pytest.approx(5 * (100.0 - 95.0))  # short profit on the half
    assert pf.equity({}) == pytest.approx(100_025.0)


def test_slippage_and_fees_charged():
    ex = ExecutionConfig(slippage_bps=10.0, commission_bps=10.0)
    sim = ExecutionSimulator(ex, RiskConfig())
    pf = Portfolio(100_000.0, tf_seconds=3600)
    pos = _open_long(pf)
    trades = sim.manage_bar(pf, pos, _bar(T1, 100.0, 100.5, 94.0, 94.5))
    t = trades[0]
    fill = 95.0 * (1 - 0.001)
    fee = 10 * fill * 0.001
    assert t.pnl == pytest.approx(10 * (fill - 100.0) - fee)


def test_full_exit_at_final_target():
    pf = Portfolio(100_000.0, tf_seconds=3600)
    sim = _frictionless_sim()
    pos = _open_long(pf)
    trades = sim.manage_bar(pf, pos, _bar(T1, 100.0, 116.0, 99.9, 115.5))
    assert len(trades) == 1
    assert trades[0].reason == "target"
    # half at 105, half at 115
    assert trades[0].pnl == pytest.approx(5 * 5.0 + 5 * 15.0)
