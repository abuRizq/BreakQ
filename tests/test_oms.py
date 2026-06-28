"""The pure OMS: bracket planning, trailing, and reconciliation."""
import pandas as pd
import pytest

from breakq.shared.config import RiskConfig, ExecutionConfig
from breakq.domain.models import Signal
from breakq.domain.execution.orders import (
    AccountSnapshot, BrokerPosition, OrderReport, OrderRole, OrderSide,
    OrderStatus, OrderType, SymbolFilters,
)
from breakq.domain.execution.oms import (
    OrderPlanner, Reconciler, client_order_id,
)


def _filters():
    return SymbolFilters("BTCUSDT", tick_size="0.10", step_size="0.001",
                         min_qty="0.001", min_notional="5")


def _signal(direction="long", entry=27000.0, stop=26460.0):
    s = 1 if direction == "long" else -1
    targets = tuple(entry + s * r * abs(entry - stop) for r in (1, 2, 3))
    return Signal(ts=pd.Timestamp("2024-01-01", tz="UTC"), symbol="BTCUSDT",
                  timeframe="4h", strategy="breakout", direction=direction,
                  entry=entry, stop=stop, targets=targets, atr=270.0,
                  score=80.0, grade="A", signal_id="abc12345-de00-1111-2222-333344445555")


def _planner(**kw):
    risk = RiskConfig(risk_per_trade=0.01, stop_atr_mult=2.0, max_position_pct=0.5,
                      qty_step=0.0)
    exe = ExecutionConfig(tp1_fraction=0.5, trail_atr_mult=3.0,
                          exit_at_final_target=True, **kw)
    return OrderPlanner(risk, exe, leverage=5)


# ── client order ids ──────────────────────────────────────────────────────────
def test_client_order_id_is_deterministic_and_venue_safe():
    a = client_order_id("abc12345-de00-1111", OrderRole.STOP)
    b = client_order_id("abc12345-de00-1111", OrderRole.STOP)
    assert a == b                      # idempotent: same logical order -> same id
    assert len(a) <= 36 and "-" in a and a.replace("-", "").isalnum()
    # different roles / seq -> different ids
    assert client_order_id("abc", OrderRole.ENTRY) != client_order_id("abc", OrderRole.STOP)
    assert client_order_id("abc", OrderRole.STOP, 1) != client_order_id("abc", OrderRole.STOP, 2)


# ── entry sizing ──────────────────────────────────────────────────────────────
def test_plan_entry_sizes_like_backtest_and_rounds_to_filters():
    plan = _planner().plan_entry(_signal(), _filters(), equity=10_000,
                                 available_margin=10_000)
    # 1% of 10k = $100 risk; per-unit risk = 540 -> 0.185 BTC.
    assert plan.qty == pytest.approx(0.185, abs=1e-3)
    assert plan.entry.type is OrderType.MARKET
    assert plan.entry.side is OrderSide.BUY
    assert plan.entry.reduce_only is False


def test_plan_entry_respects_available_margin_cap():
    # Tiny free margin caps the size below the risk-based qty.
    plan = _planner().plan_entry(_signal(), _filters(), equity=10_000,
                                 available_margin=100.0)
    # margin cap: 0.98 * 100 * 5 / 27000 ~= 0.018 BTC, well below 0.185.
    assert plan.qty < 0.05


def test_plan_entry_returns_none_when_below_min_notional():
    plan = _planner().plan_entry(_signal(), _filters(), equity=10.0,
                                 available_margin=10.0)
    assert plan is None


# ── protective bracket ────────────────────────────────────────────────────────
def test_protection_has_serverside_stop_closeposition():
    pl = _planner()
    plan = pl.plan_entry(_signal(), _filters(), 10_000, available_margin=10_000)
    orders = pl.plan_protection(plan, plan.qty, _filters())
    stops = [o for o in orders if o.type is OrderType.STOP_MARKET]
    assert len(stops) == 1
    stop = stops[0]
    assert stop.close_position is True          # always closes the whole position
    assert stop.side is OrderSide.SELL          # exit side for a long
    assert stop.reduce_only is False            # closePosition implies reduce-only
    assert stop.stop_price == pytest.approx(26460.0)


def test_protection_has_partial_tp1_and_final():
    pl = _planner()
    plan = pl.plan_entry(_signal(), _filters(), 10_000, available_margin=10_000)
    orders = pl.plan_protection(plan, plan.qty, _filters())
    tps = [o for o in orders if o.type is OrderType.TAKE_PROFIT_MARKET]
    assert len(tps) == 2
    partial = [o for o in tps if o.reduce_only]
    final = [o for o in tps if o.close_position]
    assert len(partial) == 1 and len(final) == 1
    assert partial[0].quantity == pytest.approx(plan.qty * 0.5, abs=1e-3)


def test_protection_short_uses_buy_exit_side():
    pl = _planner()
    plan = pl.plan_entry(_signal("short", 27000, 27540), _filters(), 10_000,
                         available_margin=10_000)
    orders = pl.plan_protection(plan, plan.qty, _filters())
    assert all(o.side is OrderSide.BUY for o in orders)


# ── trailing ──────────────────────────────────────────────────────────────────
def test_trail_only_tightens():
    pl = _planner()
    f = _filters()
    # long, high_water 28000, atr 270, trail 3*270=810 -> 27190; current stop 26460
    new = pl.trail_stop_price("long", 28000, 270, 26460, f)
    assert new == pytest.approx(27190.0)
    # already tighter than the trail -> no update
    assert pl.trail_stop_price("long", 28000, 270, 27500, f) is None


# ── reconciliation ────────────────────────────────────────────────────────────
def _snap(positions, orders):
    return AccountSnapshot(
        ts=pd.Timestamp("2024-01-01", tz="UTC"), total_wallet_balance=10_000,
        available_balance=9_000, equity=10_000, positions=positions,
        open_orders=tuple(orders),
    )


def _stop_order(symbol, side=OrderSide.SELL):
    return OrderReport(symbol, "cid", "1", side, OrderType.STOP_MARKET,
                       OrderStatus.NEW, orig_qty=0.0, close_position=True,
                       role=OrderRole.STOP)


def test_reconcile_clean_when_position_has_stop():
    pos = {"BTCUSDT": BrokerPosition("BTCUSDT", 0.5, 27000)}
    rep = Reconciler().reconcile(_snap(pos, [_stop_order("BTCUSDT")]), {"BTCUSDT"})
    assert rep.clean


def test_reconcile_flags_naked_position():
    pos = {"BTCUSDT": BrokerPosition("BTCUSDT", 0.5, 27000)}
    rep = Reconciler().reconcile(_snap(pos, []), {"BTCUSDT"})   # no stop order!
    assert rep.protective_gaps == ("BTCUSDT",)


def test_reconcile_flags_closed_and_stale():
    # We manage BTC but it is flat on the venue, with a leftover TP order resting.
    leftover = OrderReport("BTCUSDT", "tp", "2", OrderSide.SELL,
                           OrderType.TAKE_PROFIT_MARKET, OrderStatus.NEW,
                           orig_qty=0.1, reduce_only=True, role=OrderRole.TAKE_PROFIT)
    rep = Reconciler().reconcile(_snap({}, [leftover]), {"BTCUSDT"})
    assert rep.closed == ("BTCUSDT",)
    assert "BTCUSDT" in rep.stale_orders


def test_reconcile_flags_orphan_position():
    pos = {"ETHUSDT": BrokerPosition("ETHUSDT", 1.0, 1800)}
    rep = Reconciler().reconcile(_snap(pos, [_stop_order("ETHUSDT")]), set())
    assert rep.orphans == ("ETHUSDT",)
