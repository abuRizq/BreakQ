import pytest

from breakq.shared.config import RiskConfig
from breakq.domain.risk import make_levels, position_size


def test_levels_long_and_short():
    cfg = RiskConfig(stop_atr_mult=2.0, target_r_multiples=(1.0, 2.0, 3.0))
    lv = make_levels("long", 100.0, 2.5, cfg)
    assert lv.stop == pytest.approx(95.0)
    assert lv.targets == pytest.approx((105.0, 110.0, 115.0))
    sv = make_levels("short", 100.0, 2.5, cfg)
    assert sv.stop == pytest.approx(105.0)
    assert sv.targets == pytest.approx((95.0, 90.0, 85.0))


def test_position_size_risk_based():
    cfg = RiskConfig(risk_per_trade=0.01, max_position_pct=0.25)
    qty = position_size(100_000.0, 100.0, 95.0, cfg)
    assert qty == pytest.approx(200.0)  # $1000 risk / $5 per unit


def test_position_size_notional_cap():
    cfg = RiskConfig(risk_per_trade=0.01, max_position_pct=0.25)
    qty = position_size(100_000.0, 100.0, 99.9, cfg)
    assert qty == pytest.approx(250.0)  # capped at $25k notional


def test_position_size_qty_step_and_guards():
    cfg = RiskConfig(risk_per_trade=0.01, max_position_pct=0.25, qty_step=1.0)
    qty = position_size(100_000.0, 99.0, 95.7, cfg)
    assert qty == int(qty)
    assert position_size(100_000.0, 100.0, 100.0, cfg) == 0.0  # zero risk distance
    assert position_size(0.0, 100.0, 95.0, cfg) == 0.0
