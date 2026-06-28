"""The deterministic in-memory exchange used for dry-run + as the test venue."""
import pytest

from breakq.domain.execution.orders import (
    OrderRejected, OrderRequest, OrderRole, OrderSide, OrderStatus, OrderType,
    SymbolFilters,
)
from breakq.infrastructure.broker import FakeBroker


def _broker(**kw):
    f = SymbolFilters("BTCUSDT", tick_size="0.10", step_size="0.001",
                      min_qty="0.001", min_notional="5")
    b = FakeBroker(balance=10_000, fee_rate=0.0004, leverage=5,
                   filters={"BTCUSDT": f}, clock=lambda: 1_700_000_000_000, **kw)
    b.set_mark("BTCUSDT", 27_000.0)
    return b


def _market_buy(qty=0.1, cid="e1"):
    return OrderRequest("BTCUSDT", OrderSide.BUY, OrderType.MARKET, quantity=qty,
                        client_order_id=cid, role=OrderRole.ENTRY)


def test_market_fill_opens_position_and_charges_fee():
    b = _broker()
    rep = b.place_order(_market_buy(0.1))
    assert rep.status is OrderStatus.FILLED and rep.executed_qty == pytest.approx(0.1)
    snap = b.account_snapshot()
    assert snap.position("BTCUSDT").qty == pytest.approx(0.1)
    # fee = 0.1*27000*0.0004 = 1.08 charged to the wallet
    assert snap.equity == pytest.approx(10_000 - 1.08, abs=1e-6)


def test_idempotent_placement_no_double_fill():
    b = _broker()
    r1 = b.place_order(_market_buy(0.1, cid="dup"))
    r2 = b.place_order(_market_buy(0.1, cid="dup"))   # same client id
    assert r1.exchange_order_id == r2.exchange_order_id
    assert b.account_snapshot().position("BTCUSDT").qty == pytest.approx(0.1)


def test_stop_market_closeposition_triggers_and_bounds_loss():
    b = _broker()
    b.place_order(_market_buy(0.1))
    stop = OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.STOP_MARKET,
                        stop_price=26_460.0, close_position=True,
                        client_order_id="s1", role=OrderRole.STOP)
    b.place_order(stop)
    assert len(b.open_orders("BTCUSDT")) == 1
    # price still above stop -> no trigger
    assert b.mark("BTCUSDT", 26_800.0) == []
    # cross the stop -> closePosition fills, position flat
    filled = b.mark("BTCUSDT", 26_450.0)
    assert [r.role for r in filled] == [OrderRole.STOP]
    snap = b.account_snapshot()
    assert snap.live_positions() == {}
    # realized loss ~ 0.1 * (26460-27000) = -54 plus fees
    assert snap.equity < 10_000 and snap.equity > 9_900


def test_reduce_only_market_without_position_is_rejected():
    b = _broker()
    req = OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.MARKET, quantity=0.1,
                       reduce_only=True, client_order_id="r1")
    with pytest.raises(OrderRejected) as exc:
        b.place_order(req)
    assert exc.value.code == -2022


def test_bad_lot_size_is_rejected():
    b = _broker()
    req = OrderRequest("BTCUSDT", OrderSide.BUY, OrderType.MARKET,
                       quantity=0.00055, client_order_id="x")  # not a step multiple
    with pytest.raises(OrderRejected) as exc:
        b.place_order(req)
    assert exc.value.code == -1111


def test_immediate_trigger_guard():
    b = _broker()
    b.place_order(_market_buy(0.1))
    # A SELL stop placed ABOVE the mark would immediately trigger -> -2021
    bad = OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.STOP_MARKET,
                       stop_price=27_500.0, close_position=True, client_order_id="b")
    with pytest.raises(OrderRejected) as exc:
        b.place_order(bad)
    assert exc.value.code == -2021


def test_cancel_all_clears_resting_orders():
    b = _broker()
    b.place_order(_market_buy(0.1))
    b.place_order(OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.STOP_MARKET,
                               stop_price=26_460.0, close_position=True,
                               client_order_id="s1", role=OrderRole.STOP))
    b.place_order(OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.TAKE_PROFIT_MARKET,
                               stop_price=28_000.0, quantity=0.05, reduce_only=True,
                               client_order_id="t1", role=OrderRole.TAKE_PROFIT))
    assert len(b.open_orders("BTCUSDT")) == 2
    b.cancel_all("BTCUSDT")
    assert b.open_orders("BTCUSDT") == []


def test_take_profit_partial_then_final_close():
    b = _broker()
    b.place_order(_market_buy(0.1))
    b.place_order(OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.TAKE_PROFIT_MARKET,
                               stop_price=27_540.0, quantity=0.05, reduce_only=True,
                               client_order_id="tp1", role=OrderRole.TAKE_PROFIT))
    b.place_order(OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.TAKE_PROFIT_MARKET,
                               stop_price=28_620.0, close_position=True,
                               client_order_id="tpf", role=OrderRole.TAKE_PROFIT))
    # hit TP1: partial reduce
    b.mark("BTCUSDT", 27_540.0)
    assert b.account_snapshot().position("BTCUSDT").qty == pytest.approx(0.05)
    # hit final: close remainder
    b.mark("BTCUSDT", 28_620.0)
    snap = b.account_snapshot()
    assert snap.live_positions() == {}
    assert snap.equity > 10_000   # net winning round-trip


def test_short_position_pnl():
    b = _broker()
    b.place_order(OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.MARKET,
                               quantity=0.1, client_order_id="se"))
    snap = b.account_snapshot()
    assert snap.position("BTCUSDT").qty == pytest.approx(-0.1)
    # price falls -> short gains
    b.set_mark("BTCUSDT", 26_000.0)
    assert b.account_snapshot().equity > 10_000
