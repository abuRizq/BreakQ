"""Order value objects + the safety-critical SymbolFilters rounding grid."""
import pytest

from breakq.domain.execution.orders import (
    AccountSnapshot, BrokerPosition, OrderRequest, OrderRole, OrderSide,
    OrderStatus, OrderType, SymbolFilters,
)


def _f():
    return SymbolFilters("BTCUSDT", tick_size="0.10", step_size="0.001",
                         min_qty="0.001", max_qty="120", min_notional="5")


# ── rounding ──────────────────────────────────────────────────────────────────
def test_qty_rounds_down_to_step_never_up():
    f = _f()
    # 0.0048735 must floor to 0.004 (never 0.005) so we never over-size.
    assert f.round_qty(0.0048735) == pytest.approx(0.004)
    assert f.round_qty(0.001999) == pytest.approx(0.001)
    assert f.round_qty(0.0009) == 0.0  # below one step => zero


def test_qty_clamped_to_max():
    f = _f()
    assert f.round_qty(999) == pytest.approx(120.0)


def test_price_rounds_to_tick_with_protective_bias():
    f = _f()
    assert f.round_price(27123.4567) == pytest.approx(27123.5)   # nearest
    # A long's protective SELL stop rounds DOWN (stays at/below requested level).
    assert f.round_stop_price(27123.45, OrderSide.SELL) == pytest.approx(27123.4)
    # A short's protective BUY stop rounds UP.
    assert f.round_stop_price(27123.41, OrderSide.BUY) == pytest.approx(27123.5)


def test_no_binary_float_drift():
    # 0.1 increments: a naive float loop drifts; Decimal must be exact.
    f = SymbolFilters("X", tick_size="0.1", step_size="0.1", min_qty="0.1",
                      min_notional="0")
    assert f.round_qty(0.3) == pytest.approx(0.3)
    assert f.round_price(2.7) == pytest.approx(2.7)


def test_min_notional_and_min_qty_gate():
    f = _f()
    assert f.is_tradeable(0.001, 27000) is True        # 0.001*27000=27 > 5
    assert f.is_tradeable(0.001, 1000) is False         # notional 1 < 5
    assert f.is_tradeable(0.0005, 27000) is False       # below min_qty
    assert f.is_tradeable(0.0, 27000) is False


# ── OrderRequest invariants ───────────────────────────────────────────────────
def test_close_position_and_reduce_only_are_exclusive():
    with pytest.raises(ValueError):
        OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.STOP_MARKET,
                     stop_price=100, close_position=True, reduce_only=True)


def test_stop_order_requires_stop_price():
    with pytest.raises(ValueError):
        OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.STOP_MARKET, quantity=1)


def test_limit_requires_price():
    with pytest.raises(ValueError):
        OrderRequest("BTCUSDT", OrderSide.BUY, OrderType.LIMIT, quantity=1)


def test_quantity_required_unless_close_position():
    with pytest.raises(ValueError):
        OrderRequest("BTCUSDT", OrderSide.BUY, OrderType.MARKET, quantity=0)
    # close_position needs no quantity
    OrderRequest("BTCUSDT", OrderSide.SELL, OrderType.STOP_MARKET,
                 stop_price=100, close_position=True)


def test_side_helpers():
    assert OrderSide.for_entry("long") is OrderSide.BUY
    assert OrderSide.for_exit("long") is OrderSide.SELL
    assert OrderSide.for_entry("short") is OrderSide.SELL
    assert OrderSide.BUY.opposite is OrderSide.SELL


# ── AccountSnapshot helpers ───────────────────────────────────────────────────
def test_snapshot_live_positions_filters_flat():
    snap = AccountSnapshot.empty(equity=1000)
    assert snap.live_positions() == {}
    snap = AccountSnapshot(
        ts=snap.ts, total_wallet_balance=1000, available_balance=1000, equity=1000,
        positions={
            "BTCUSDT": BrokerPosition("BTCUSDT", qty=0.5, entry_price=27000),
            "ETHUSDT": BrokerPosition("ETHUSDT", qty=0.0, entry_price=0),
        },
    )
    assert set(snap.live_positions()) == {"BTCUSDT"}
    assert snap.position("BTCUSDT").direction == "long"


def test_order_status_open_terminal():
    assert OrderStatus.NEW.is_open and not OrderStatus.NEW.is_terminal
    assert OrderStatus.FILLED.is_terminal and not OrderStatus.FILLED.is_open
