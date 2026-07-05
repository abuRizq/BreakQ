"""MT5 (FTMO) broker adapter — unit + end-to-end coverage with a FAKE terminal.

The ``MetaTrader5`` package is Windows-only and needs a running terminal, so the
adapter is built to accept an injected ``mt5`` module.  ``FakeMT5`` below is a
small but faithful stand-in for the subset of the MT5 API the adapter uses
(constants, account/symbol/tick/position/order objects, and ``order_send`` with
netting semantics), so the whole translation layer — lot conversion, attaching a
protective SL/TP to the position, synthesising resting protective orders for the
Reconciler, idempotency, and the preflight safety gate — is exercised
deterministically with no network and no terminal.

The capstone is ``test_live_trader_end_to_end_on_mt5``: the REAL ``LiveTrader``
runs a full cycle against ``MT5Broker(FakeMT5())`` and a stub scanner, proving the
FTMO adapter honours the exact OMS/reconciler contract the Binance adapter does.
"""
from types import SimpleNamespace

import pandas as pd
import pytest

from breakq.shared.config import EngineConfig
from breakq.domain.models import Signal
from breakq.domain.execution.orders import (
    AuthError, BrokerError, OrderRejected, OrderRequest, OrderRole, OrderSide,
    OrderType, TransientBrokerError,
)
from breakq.infrastructure.broker.mt5 import (
    MARGIN_MODE_EXCHANGE, MARGIN_MODE_RETAIL_HEDGING, MARGIN_MODE_RETAIL_NETTING,
    MT5Broker, TRADE_MODE_DEMO, TRADE_MODE_REAL,
)
from breakq.infrastructure.data.mt5 import MT5Provider


# ── a faithful in-memory fake of the MetaTrader5 module ─────────────────────────
class FakeMT5:
    # action / order-type / filling / position-type / time constants
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_REMOVE = 8
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    ORDER_TYPE_BUY_STOP = 4
    ORDER_TYPE_SELL_STOP = 5
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    SYMBOL_FILLING_FOK = 1
    SYMBOL_FILLING_IOC = 2
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    TIMEFRAME_H4 = 16385

    def __init__(self, *, balance=100_000.0, currency="USD",
                 trade_mode=TRADE_MODE_DEMO, margin_mode=MARGIN_MODE_RETAIL_NETTING,
                 trade_allowed=True, contract_size=1.0):
        self._balance = balance
        self._currency = currency
        self._trade_mode = trade_mode
        self._margin_mode = margin_mode
        self._trade_allowed = trade_allowed
        self._contract = contract_size
        self._price = {"BTCUSD": 27_000.0, "ETHUSD": 1_800.0}
        self._positions: list[SimpleNamespace] = []
        self._orders: list[SimpleNamespace] = []
        self._ticket = 1000
        self._err = (0, "ok")
        self.sent: list[dict] = []
        self.initialized = False

    # connection
    def initialize(self, **kw):
        self.initialized = True
        return True

    def shutdown(self):
        self.initialized = False

    def last_error(self):
        return self._err

    # account / terminal
    def account_info(self):
        equity = self._balance + sum(p.profit for p in self._positions)
        return SimpleNamespace(
            login=12345, server="FTMO-Demo", currency=self._currency,
            balance=self._balance, equity=equity, margin_free=equity,
            leverage=100, trade_mode=self._trade_mode, margin_mode=self._margin_mode)

    def terminal_info(self):
        return SimpleNamespace(trade_allowed=self._trade_allowed)

    # symbols / ticks
    def symbol_info(self, sym):
        if sym not in self._price:
            return None
        return SimpleNamespace(
            visible=True, trade_contract_size=self._contract, volume_step=0.01,
            volume_min=0.01, volume_max=100.0, trade_tick_size=0.01, point=0.01,
            digits=2, filling_mode=self.SYMBOL_FILLING_FOK,
            currency_profit=self._currency)

    def symbol_select(self, sym, on=True):
        return sym in self._price

    def symbol_info_tick(self, sym):
        px = self._price.get(sym, 0.0)
        return SimpleNamespace(ask=px + 1.0, bid=px - 1.0, time=1_700_000_000)

    # positions / orders
    def positions_get(self, symbol=None):
        return tuple(p for p in self._positions
                     if symbol is None or p.symbol == symbol)

    def orders_get(self, symbol=None):
        return tuple(o for o in self._orders
                     if symbol is None or o.symbol == symbol)

    def _next(self):
        self._ticket += 1
        return self._ticket

    def order_send(self, req):
        self.sent.append(dict(req))
        action = req["action"]
        if action == self.TRADE_ACTION_DEAL:
            return self._deal(req)
        if action == self.TRADE_ACTION_SLTP:
            for p in self._positions:
                if p.ticket == req["position"]:
                    p.sl, p.tp = req["sl"], req["tp"]
            return SimpleNamespace(retcode=10009, order=req["position"], price=0.0,
                                   volume=0.0, comment="sltp")
        if action == self.TRADE_ACTION_PENDING:
            tkt = self._next()
            self._orders.append(SimpleNamespace(
                ticket=tkt, symbol=req["symbol"], type=req["type"],
                volume_current=req["volume"], price_open=req["price"],
                comment=req.get("comment", "")))
            return SimpleNamespace(retcode=10009, order=tkt, price=req["price"],
                                   volume=req["volume"], comment="pending")
        if action == self.TRADE_ACTION_REMOVE:
            self._orders = [o for o in self._orders if o.ticket != req["order"]]
            return SimpleNamespace(retcode=10009, order=req["order"], price=0.0,
                                   volume=0.0, comment="removed")
        return SimpleNamespace(retcode=10013, order=0, price=0.0, volume=0.0,
                               comment="bad request")

    def _deal(self, req):
        sym, vol, price = req["symbol"], req["volume"], req["price"]
        buy = req["type"] == self.ORDER_TYPE_BUY
        # A deal bound to a specific position ticket closes/reduces THAT ticket
        # (how a hedging account is flattened by the adapter).
        pos_ticket = req.get("position")
        if pos_ticket:
            p = next((x for x in self._positions if x.ticket == pos_ticket), None)
            if p is not None:
                if vol >= p.volume - 1e-9:
                    self._positions.remove(p)
                else:
                    p.volume -= vol
            return SimpleNamespace(retcode=10009, order=self._next(), price=price,
                                   volume=vol, comment=req.get("comment", ""))
        if self._margin_mode == MARGIN_MODE_RETAIL_HEDGING:
            # Hedging: every unbound deal OPENS a new position (no netting).
            self._positions.append(SimpleNamespace(
                ticket=self._next(), symbol=sym, volume=vol,
                type=self.POSITION_TYPE_BUY if buy else self.POSITION_TYPE_SELL,
                price_open=price, price_current=price, sl=0.0, tp=0.0, profit=0.0))
            return SimpleNamespace(retcode=10009, order=self._next(), price=price,
                                   volume=vol, comment=req.get("comment", ""))
        # Netting: an opposite deal nets against the single symbol position.
        signed = vol if buy else -vol
        pos = next((p for p in self._positions if p.symbol == sym), None)
        if pos is None:
            self._positions.append(SimpleNamespace(
                ticket=self._next(), symbol=sym, volume=vol,
                type=self.POSITION_TYPE_BUY if buy else self.POSITION_TYPE_SELL,
                price_open=price, price_current=price, sl=0.0, tp=0.0, profit=0.0))
        else:
            cur = pos.volume if pos.type == self.POSITION_TYPE_BUY else -pos.volume
            net = cur + signed
            if abs(net) < 1e-9:
                self._positions.remove(pos)
            else:
                pos.type = (self.POSITION_TYPE_BUY if net > 0
                            else self.POSITION_TYPE_SELL)
                pos.volume = abs(net)
        return SimpleNamespace(retcode=10009, order=self._next(), price=price,
                               volume=vol, comment=req.get("comment", ""))

    # data (for the provider, exercised elsewhere)
    def copy_rates_from_pos(self, sym, tf, start, count):
        import numpy as np
        n = count
        t = 1_700_000_000 + np.arange(n) * 14400
        return np.array(
            [(int(t[i]), 100.0, 101.0, 99.0, 100.5, 1000, 0, 0) for i in range(n)],
            dtype=[("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"),
                   ("close", "f8"), ("tick_volume", "i8"), ("spread", "i8"),
                   ("real_volume", "i8")])


class _ScriptedMT5(FakeMT5):
    """FakeMT5 whose market DEALs return a scripted retcode sequence before the
    (real) fill, advancing the quote on each requote so a fresh-tick re-read is
    observable.  Lets the best-execution retry loop be exercised deterministically."""
    def __init__(self, deal_script, *, price_step=0.0, fill_offset=0.0, **kw):
        super().__init__(**kw)
        self._script = list(deal_script)
        self._price_step = price_step
        self._fill_offset = fill_offset
        self.deal_attempts = 0

    def order_send(self, req):
        if req["action"] == self.TRADE_ACTION_DEAL:
            self.deal_attempts += 1
            if self._script:
                code = self._script.pop(0)
                self.sent.append(dict(req))   # record the rejected attempt
                if code == 10004 and self._price_step:
                    self._price[req["symbol"]] += self._price_step  # market moved
                return SimpleNamespace(retcode=code, order=0, price=0.0,
                                       volume=0.0, comment=f"scripted {code}")
            if self._fill_offset:             # fill away from the submitted price
                self.sent.append(dict(req))
                res = self._deal(req)
                res.price = req["price"] + self._fill_offset
                return res
        return super().order_send(req)


def _broker(fake=None, **kw):
    kw.setdefault("requote_backoff_ms", 0)   # keep tests fast (no real sleeps)
    return MT5Broker(mt5=fake or FakeMT5(), demo=True, quote_asset="USD", **kw)


# ── filters / lot conversion ────────────────────────────────────────────────────
def test_filters_are_in_base_unit_space():
    fake = FakeMT5(contract_size=10.0)
    b = _broker(fake)
    f = b.exchange_filters("BTCUSD")
    # step = volume_step (0.01) * contract (10) ; min = volume_min (0.01) * 10
    assert float(f.step_size) == pytest.approx(0.1)
    assert float(f.min_qty) == pytest.approx(0.1)
    assert float(f.tick_size) == pytest.approx(0.01)


def test_lot_conversion_rounds_down_to_step():
    fake = FakeMT5(contract_size=1.0)
    b = _broker(fake)
    meta = b._symbol_meta("BTCUSD")
    assert b._to_lots(1.857, meta) == pytest.approx(1.85)   # step 0.01, round down
    assert b._to_lots(0.005, meta) == 0.0                    # below volume_min 0.01


def test_unknown_symbol_rejected():
    b = _broker()
    with pytest.raises(OrderRejected):
        b.exchange_filters("NOPE")


# ── market entry + attaching protection ──────────────────────────────────────────
def _entry(symbol="BTCUSD", side=OrderSide.BUY, qty=1.5):
    return OrderRequest(symbol=symbol, side=side, type=OrderType.MARKET,
                        quantity=qty, role=OrderRole.ENTRY,
                        client_order_id="bq-sig1-E", signal_id="sig1")


def test_market_entry_opens_position_and_snapshot_maps_it():
    fake = FakeMT5(contract_size=1.0)
    b = _broker(fake)
    rep = b.place_order(_entry(qty=1.5))
    assert rep.status.value == "FILLED"
    assert rep.executed_qty == pytest.approx(1.5)        # base units = lots * contract
    snap = b.account_snapshot()
    pos = snap.position("BTCUSD")
    assert pos is not None and pos.qty == pytest.approx(1.5) and pos.direction == "long"


def test_protective_stop_attaches_to_position_and_is_seen_by_reconciler():
    fake = FakeMT5(contract_size=1.0)
    b = _broker(fake)
    b.place_order(_entry(qty=1.5))
    stop = OrderRequest(symbol="BTCUSD", side=OrderSide.SELL,
                        type=OrderType.STOP_MARKET, stop_price=26_000.0,
                        close_position=True, role=OrderRole.STOP,
                        client_order_id="bq-sig1-S", signal_id="sig1")
    b.place_order(stop)
    # SL is attached to the position itself...
    assert fake._positions[0].sl == pytest.approx(26_000.0)
    # ...and surfaces as a resting STOP_MARKET on the SELL (exit) side so the
    # Reconciler's naked-position check is satisfied.
    snap = b.account_snapshot()
    stops = [o for o in snap.open_orders_for("BTCUSD")
             if o.type is OrderType.STOP_MARKET and o.side is OrderSide.SELL]
    assert len(stops) == 1 and stops[0].stop_price == pytest.approx(26_000.0)


def test_trail_overwrites_sl_without_naked_window():
    fake = FakeMT5(contract_size=1.0)
    b = _broker(fake)
    b.place_order(_entry(qty=1.5))
    for px, cid in ((26_000.0, "bq-sig1-S"), (26_500.0, "bq-sig1-S1")):
        b.place_order(OrderRequest(
            symbol="BTCUSD", side=OrderSide.SELL, type=OrderType.STOP_MARKET,
            stop_price=px, close_position=True, role=OrderRole.STOP,
            client_order_id=cid, signal_id="sig1"))
    # cancelling the old SL id is a deliberate no-op (SL still live)...
    b.cancel_order("BTCUSD", "bq-sig1-S")
    assert fake._positions[0].sl == pytest.approx(26_500.0)  # never went naked


def test_reduce_only_flatten_closes_position():
    fake = FakeMT5(contract_size=1.0)
    b = _broker(fake)
    b.place_order(_entry(qty=1.5))
    flat = OrderRequest(symbol="BTCUSD", side=OrderSide.SELL, type=OrderType.MARKET,
                        quantity=1.5, reduce_only=True, role=OrderRole.FLATTEN,
                        client_order_id="bq-flat-X", signal_id="flat")
    b.place_order(flat)
    assert b.account_snapshot().position("BTCUSD") is None


def test_reduce_only_with_no_position_rejected():
    b = _broker()
    with pytest.raises(OrderRejected):
        b.place_order(OrderRequest(
            symbol="BTCUSD", side=OrderSide.SELL, type=OrderType.MARKET,
            quantity=1.0, reduce_only=True, role=OrderRole.FLATTEN,
            client_order_id="bq-x-X", signal_id="x"))


def test_idempotent_place_does_not_double_act():
    fake = FakeMT5(contract_size=1.0)
    b = _broker(fake)
    r1 = b.place_order(_entry(qty=1.5))
    deals_after_first = sum(1 for s in fake.sent if s["action"] == FakeMT5.TRADE_ACTION_DEAL)
    r2 = b.place_order(_entry(qty=1.5))   # same client_order_id
    deals_after_second = sum(1 for s in fake.sent if s["action"] == FakeMT5.TRADE_ACTION_DEAL)
    assert r1 is r2
    assert deals_after_first == deals_after_second == 1


# ── best-execution: requote retry, fill-mode fallback, slippage telemetry ─────────
def test_market_requote_then_fill_rereads_fresh_price():
    # Two requotes, each moving the market, then a fill: the loop must chase the
    # NEW quote (not resubmit the stale price) and report the requote count.
    fake = _ScriptedMT5([10004, 10004], price_step=5.0, contract_size=1.0)
    b = _broker(fake, max_requotes=3)
    rep = b.place_order(_entry(side=OrderSide.BUY, qty=1.5))
    assert rep.status.value == "FILLED"
    assert fake.deal_attempts == 3                 # 2 requotes + 1 fill
    # initial ask 27001; +5 per requote => filled near 27011 (fresh price captured)
    assert rep.avg_price == pytest.approx(27_011.0)
    assert rep.raw["requotes"] == 2


def test_market_invalid_fill_falls_back_filling_mode():
    fake = _ScriptedMT5([10030], contract_size=1.0)   # filling policy unsupported
    b = _broker(fake, max_requotes=3)
    rep = b.place_order(_entry(side=OrderSide.BUY, qty=1.5))
    assert rep.status.value == "FILLED"
    deals = [s for s in fake.sent if s["action"] == FakeMT5.TRADE_ACTION_DEAL]
    # FOK was rejected (10030); the retry used the next allowed mode (RETURN) at
    # the SAME price — no requote, just a filling-policy fallback.
    assert deals[-1]["type_filling"] == FakeMT5.ORDER_FILLING_RETURN


def test_non_retryable_rejection_raises_without_retry():
    fake = _ScriptedMT5([10019], contract_size=1.0)   # 10019 = no money
    b = _broker(fake, max_requotes=3)
    with pytest.raises(OrderRejected):
        b.place_order(_entry(side=OrderSide.BUY, qty=1.5))
    assert fake.deal_attempts == 1                 # a real rejection is NOT retried


def test_timeout_is_not_retried_in_loop():
    # A timeout means a deal MAY have landed -> never resubmit a market DEAL
    # in-loop (no double-fill); surface it so the reconciler handles it next cycle.
    fake = _ScriptedMT5([10012], contract_size=1.0)   # 10012 = timeout
    b = _broker(fake, max_requotes=3)
    with pytest.raises(TransientBrokerError):
        b.place_order(_entry(side=OrderSide.BUY, qty=1.5))
    assert fake.deal_attempts == 1


def test_requote_budget_exhausted_raises_transient_and_opens_nothing():
    fake = _ScriptedMT5([10004, 10004, 10004, 10004], price_step=1.0,
                        contract_size=1.0)
    b = _broker(fake, max_requotes=2)              # => 3 attempts, all requote
    with pytest.raises(TransientBrokerError):
        b.place_order(_entry(side=OrderSide.BUY, qty=1.5))
    assert fake.deal_attempts == 3
    assert b.account_snapshot().position("BTCUSD") is None   # never filled


def test_fill_records_slippage_telemetry():
    fake = _ScriptedMT5([], fill_offset=2.0, contract_size=1.0)  # fill 2.0 above ref
    b = _broker(fake)
    rep = b.place_order(_entry(side=OrderSide.BUY, qty=1.5))
    # ref = ask = 27001; filled at 27003 => +2.0 adverse over tick_size 0.01
    assert rep.raw["ref_price"] == pytest.approx(27_001.0)
    assert rep.raw["requotes"] == 0
    assert rep.raw["slippage_points"] == pytest.approx(200.0)
    assert rep.raw["slippage_bps"] > 0


def test_slippage_sign_is_directional():
    meta = {"tick_size": 0.1}
    # BUY filled ABOVE the quote we saw = adverse (positive)
    buy = MT5Broker._slippage(OrderSide.BUY, 100.0, 100.5, meta)
    assert buy["slippage_points"] == pytest.approx(5.0)
    assert buy["slippage_bps"] == pytest.approx(50.0)
    # SELL filled ABOVE the quote = price improvement (negative)
    sell = MT5Broker._slippage(OrderSide.SELL, 100.0, 100.5, meta)
    assert sell["slippage_points"] == pytest.approx(-5.0)


# ── preflight safety gate ─────────────────────────────────────────────────────────
def test_preflight_ok_on_demo_netting():
    b = _broker()
    diag = b.preflight()
    assert diag["venue"] == "mt5_demo" and diag["netting"] is True
    assert diag["hedging"] is False and b.hedging is False


def test_preflight_accepts_hedging_and_flags_it():
    # FTMO's default is RETAIL_HEDGING; the adapter supports it (one net position
    # per symbol, close-by-ticket) rather than refusing.
    fake = FakeMT5(margin_mode=MARGIN_MODE_RETAIL_HEDGING)
    b = _broker(fake)
    diag = b.preflight()
    assert diag["netting"] is False and diag["hedging"] is True
    assert b.hedging is True


def test_preflight_refuses_exchange_mode():
    fake = FakeMT5(margin_mode=MARGIN_MODE_EXCHANGE)
    b = _broker(fake)
    with pytest.raises(BrokerError, match="EXCHANGE"):
        b.preflight()


def test_preflight_refuses_disabled_algo_trading():
    fake = FakeMT5(trade_allowed=False)
    b = _broker(fake)
    with pytest.raises(BrokerError, match="Algo"):
        b.preflight()


def test_preflight_refuses_real_account_under_demo_intent():
    fake = FakeMT5(trade_mode=TRADE_MODE_REAL)
    b = MT5Broker(mt5=fake, demo=True, quote_asset="USD")   # config says demo
    with pytest.raises(BrokerError, match="REAL-money"):
        b.preflight()


def test_preflight_warns_on_fx_currency_mismatch():
    fake = FakeMT5(currency="USD")
    # Make the symbol's profit currency differ from the account currency.
    real_info = fake.symbol_info

    def info(sym):
        si = real_info(sym)
        if si is not None:
            si.currency_profit = "JPY"
        return si
    fake.symbol_info = info
    b = _broker(fake)
    b.exchange_filters("BTCUSD")     # populate meta
    diag = b.preflight()
    assert "WARN" in diag["symbols"]["BTCUSD"]


def test_not_live_until_real_account_confirmed():
    # demo intent => is_live stays False (gates the real-capital confirmation).
    b = _broker()
    assert b.is_live is False


# ── hedging accounts (FTMO's default) ─────────────────────────────────────────────
def test_hedging_snapshot_nets_and_flatten_closes_all_tickets():
    fake = FakeMT5(contract_size=1.0, margin_mode=MARGIN_MODE_RETAIL_HEDGING)
    b = _broker(fake)
    assert b.hedging is True
    b.place_order(_entry(qty=1.5))                       # long 1.5 (ticket A)
    # a 0.5 short hedge leg (what a filled reduce-only TP1 would create on a
    # hedging venue) -> TWO tickets coexist on the symbol
    fake._positions.append(SimpleNamespace(
        ticket=fake._next(), symbol="BTCUSD", volume=0.5,
        type=FakeMT5.POSITION_TYPE_SELL, price_open=28_000.0,
        price_current=28_000.0, sl=0.0, tp=0.0, profit=0.0))
    assert len(fake._positions) == 2
    # the snapshot presents ONE net position (1.5 long - 0.5 short = 1.0 long)
    pos = b.account_snapshot().position("BTCUSD")
    assert pos.qty == pytest.approx(1.0) and pos.direction == "long"
    # a reduce-only MARKET flatten closes EVERY ticket -> truly flat
    b.place_order(OrderRequest(
        symbol="BTCUSD", side=OrderSide.SELL, type=OrderType.MARKET,
        quantity=1.0, reduce_only=True, role=OrderRole.FLATTEN,
        client_order_id="bq-flat-X", signal_id="flat"))
    assert fake._positions == []
    assert b.account_snapshot().position("BTCUSD") is None


def test_hedging_skips_resting_reduce_only_tp1():
    fake = FakeMT5(contract_size=1.0, margin_mode=MARGIN_MODE_RETAIL_HEDGING)
    b = _broker(fake)
    b.place_order(_entry(qty=1.5))
    tp1 = OrderRequest(symbol="BTCUSD", side=OrderSide.SELL,
                       type=OrderType.TAKE_PROFIT_MARKET, quantity=0.75,
                       stop_price=28_080.0, reduce_only=True,
                       role=OrderRole.TAKE_PROFIT, client_order_id="bq-sig1-T1",
                       signal_id="sig1")
    rep = b.place_order(tp1)
    assert rep.status.value == "CANCELED"     # not rested (would be a hedge leg)
    assert fake._orders == []                  # nothing pending on the venue


def test_hedging_reduce_only_with_no_position_rejected():
    fake = FakeMT5(contract_size=1.0, margin_mode=MARGIN_MODE_RETAIL_HEDGING)
    b = _broker(fake)
    with pytest.raises(OrderRejected):
        b.place_order(OrderRequest(
            symbol="BTCUSD", side=OrderSide.SELL, type=OrderType.MARKET,
            quantity=1.0, reduce_only=True, role=OrderRole.FLATTEN,
            client_order_id="bq-x-X", signal_id="x"))


# ── end-to-end through the REAL LiveTrader ────────────────────────────────────────
# A deterministic "now" shortly after the programmed 2024-01-01 00:00 4h bar
# closes, so the trader's stale-signal gate sees the signal as fresh.
_NOW = pd.Timestamp("2024-01-01 04:30", tz="UTC").to_pydatetime()


class _StubScanner:
    def __init__(self, cycles):
        self._cycles = list(cycles)
        self.last_frames = {}
        self.store = None

    def scan_once(self, sync_to_bar=False):
        sigs, frames = self._cycles.pop(0) if self._cycles else ([], {})
        self.last_frames = frames
        return sigs


def _signal():
    entry, stop = 27_000.0, 26_460.0
    targets = tuple(entry + r * (entry - stop) for r in (2.0, 3.5, 5.0))
    return Signal(ts=pd.Timestamp("2024-01-01", tz="UTC"), symbol="BTCUSD",
                  timeframe="4h", strategy="breakout", direction="long",
                  entry=entry, stop=stop, targets=targets, atr=270.0, score=80.0,
                  grade="A", signal_id="sig1")


def test_live_trader_end_to_end_on_mt5():
    from breakq.application.live import LiveTrader

    fake = FakeMT5(contract_size=1.0, balance=100_000.0)
    broker = MT5Broker(mt5=fake, demo=True, quote_asset="USD")
    cfg = EngineConfig()
    cfg.live.broker = "mt5"
    cfg.live.dry_run = False         # exercise the real adapter path (still demo)
    cfg.live.testnet = True
    cfg.scan.symbols = ["BTCUSD"]
    cfg.risk.risk_per_trade = 0.01
    cfg.risk.max_position_pct = 1.0
    cfg.risk.qty_step = 0.0

    frame = pd.DataFrame({"close": [27_000.0], "atr": [270.0]},
                         index=pd.DatetimeIndex([pd.Timestamp("2024-01-01", tz="UTC")]))
    scanner = _StubScanner([([_signal()], {"BTCUSD": frame})])
    trader = LiveTrader(scanner, broker, cfg, store=None, dry_run=False,
                        clock=lambda: _NOW)

    trader.preflight()
    trader.step()

    # The signal became a real netting position protected by a server-side SL.
    pos = fake._positions[0]
    assert pos.symbol == "BTCUSD" and pos.type == FakeMT5.POSITION_TYPE_BUY
    assert pos.sl > 0                          # protective stop attached on fill
    assert "BTCUSD" in trader.managed          # engine is now managing it
    snap = broker.account_snapshot()
    assert snap.position("BTCUSD").qty > 0


def test_live_trader_end_to_end_on_hedging_mt5():
    """Same lifecycle on a RETAIL_HEDGING account (FTMO's default): one net
    position with a server-side SL, no partial-TP1 hedge leg, and a flatten that
    closes the ticket."""
    from breakq.application.live import LiveTrader

    fake = FakeMT5(contract_size=1.0, balance=100_000.0,
                   margin_mode=MARGIN_MODE_RETAIL_HEDGING)
    broker = MT5Broker(mt5=fake, demo=True, quote_asset="USD")
    assert broker.hedging is True
    cfg = EngineConfig()
    cfg.live.broker = "mt5"
    cfg.live.dry_run = False
    cfg.live.testnet = True
    cfg.scan.symbols = ["BTCUSD"]
    cfg.risk.risk_per_trade = 0.01
    cfg.risk.max_position_pct = 1.0
    cfg.risk.qty_step = 0.0

    frame = pd.DataFrame({"close": [27_000.0], "atr": [270.0]},
                         index=pd.DatetimeIndex([pd.Timestamp("2024-01-01", tz="UTC")]))
    scanner = _StubScanner([([_signal()], {"BTCUSD": frame})])
    trader = LiveTrader(scanner, broker, cfg, store=None, dry_run=False,
                        clock=lambda: _NOW)

    trader.preflight()
    trader.step()

    # Exactly ONE hedging position, protected by a server-side SL; no resting TP1
    # hedge leg was created.
    assert len(fake._positions) == 1
    pos = fake._positions[0]
    assert pos.type == FakeMT5.POSITION_TYPE_BUY and pos.sl > 0
    assert fake._orders == []
    assert "BTCUSD" in trader.managed

    # Flatten closes the ticket -> truly flat.
    trader.flatten_all()
    assert broker.account_snapshot().position("BTCUSD") is None
    assert fake._positions == []


# ── data provider: history warm-up (fire-from-first-candle guarantee) ────────────
class _LazySyncMT5(FakeMT5):
    """Models MT5's lazy history back-fill: ``copy_rates_from_pos`` returns a short
    window until it has been polled ``ready_after`` times, then the full count —
    optionally capped at ``cap`` bars forever (a symbol the terminal can never
    fully sync).  This is the exact condition that would otherwise leave the bot
    cold for ~35 days waiting for 4h bars to accumulate."""

    def __init__(self, *, ready_after=2, short_n=50, cap=None, **kw):
        super().__init__(**kw)
        self._ready_after = ready_after
        self._short_n = short_n
        self._cap = cap
        self.rate_calls = 0

    def copy_rates_from_pos(self, sym, tf, start, count):
        self.rate_calls += 1
        avail = count if self.rate_calls > self._ready_after else self._short_n
        if self._cap is not None:
            avail = min(avail, self._cap)
        return super().copy_rates_from_pos(sym, tf, start, avail)


def test_mt5_provider_warms_full_window_across_retries():
    # The terminal only has 50 bars synced for the first two polls, then the full
    # window — a naive one-shot fetch would return 50 bars (EMA-200 all NaN, no
    # trend filter, bot cold). The retry loop must re-poll until it is warm.
    fake = _LazySyncMT5(ready_after=2, short_n=50)
    p = MT5Provider(mt5=fake, sync_backoff_s=0.0, sync_attempts=8)
    df = p.fetch_ohlcv("BTCUSD", "4h", limit=420)
    assert len(df) == 420           # full warm window on the FIRST fetch
    assert fake.rate_calls >= 3     # it re-polled until the sync completed


def test_mt5_provider_returns_deepest_window_when_history_stalls():
    # A terminal that never syncs past 150 bars: exhaust the budget and return the
    # deepest window obtained (never crash, never fewer than a single call).
    fake = _LazySyncMT5(ready_after=0, short_n=150, cap=150)
    p = MT5Provider(mt5=fake, sync_backoff_s=0.0, sync_attempts=3)
    df = p.fetch_ohlcv("BTCUSD", "4h", limit=420)
    assert len(df) == 149           # 150 raw rows minus the dropped forming bar
    assert fake.rate_calls == 3     # exhausted the retry budget


def test_mt5_provider_warmup_reports_bar_counts():
    fake = _LazySyncMT5(ready_after=0, short_n=421)  # instantly full
    p = MT5Provider(mt5=fake, sync_backoff_s=0.0)
    counts = p.warmup(["BTCUSD", "ETHUSD"], "4h", 420)
    assert counts == {"BTCUSD": 420, "ETHUSD": 420}


def test_live_trader_preflight_warms_history():
    """LiveTrader.preflight() proactively warms the scanner's provider so the first
    cycle is not cold."""
    from breakq.application.live import LiveTrader

    warmup_calls: list = []

    class _WarmProvider:
        def warmup(self, symbols, timeframe, bars):
            warmup_calls.append((tuple(symbols), timeframe, bars))
            return {s: bars for s in symbols}

    class _ScannerWithProvider(_StubScanner):
        def __init__(self, cycles):
            super().__init__(cycles)
            self.provider = _WarmProvider()

    fake = FakeMT5(contract_size=1.0)
    broker = MT5Broker(mt5=fake, demo=True, quote_asset="USD")
    cfg = EngineConfig()
    cfg.live.broker = "mt5"
    cfg.scan.symbols = ["BTCUSD", "ETHUSD"]
    cfg.scan.lookback_bars = 420
    scanner = _ScannerWithProvider([])
    trader = LiveTrader(scanner, broker, cfg, store=None, dry_run=False)

    trader.preflight()
    assert warmup_calls == [(("BTCUSD", "ETHUSD"), "4h", 420)]


def test_mt5_provider_estimates_server_clock_offset():
    """The provider learns the broker server's clock offset from the freshest
    tick (server-stamped epoch vs local UTC), so the bar clock — staleness,
    bar-close alignment, expected-bar sync — can run on the SERVER's bar
    stamps.  Only estimates near a half-hour multiple are trusted."""
    import time as _time

    fake = FakeMT5()
    p = MT5Provider(mt5=fake)
    assert p.clock_offset_s == 0.0

    # a fresh tick from a UTC+2 server (3s of tick latency)
    fake.symbol_info_tick = lambda sym: SimpleNamespace(
        ask=1.0, bid=1.0, time=_time.time() + 2 * 3600.0 - 3.0)
    p._update_clock_offset("BTCUSD")
    assert p.clock_offset_s == 2 * 3600.0

    # a stale tick (market quiet/closed) lands off the half-hour grid: rejected
    fake.symbol_info_tick = lambda sym: SimpleNamespace(
        ask=1.0, bid=1.0, time=_time.time() + 2 * 3600.0 - 700.0)
    p._update_clock_offset("BTCUSD")
    assert p.clock_offset_s == 2 * 3600.0          # unchanged

    # an absurd offset (> 26h) is never adopted
    fake.symbol_info_tick = lambda sym: SimpleNamespace(
        ask=1.0, bid=1.0, time=_time.time() + 48 * 3600.0)
    p._update_clock_offset("BTCUSD")
    assert p.clock_offset_s == 2 * 3600.0          # unchanged


def test_mt5_broker_estimates_the_venue_day_clock():
    """The BROKER exposes the same server-clock estimate as the provider (the
    Broker port's ``clock_offset_s``): the live loss guard anchors its daily
    rollover on the VENUE's day — FTMO resets the 5% line at server midnight —
    which the hybrid signal-feed book decouples from the (binance/UTC) data
    provider's clock.  None until the first grid-snapped tick, so a broker
    without a good estimate defers to the provider clock."""
    import time as _time

    fake = FakeMT5()
    b = _broker(fake)
    b.exchange_filters("BTCUSD")     # populate _meta (the tick source)
    # the fixture's fixed-epoch tick is ancient (off the 26h grid): no opinion
    assert b.clock_offset_s is None

    # a fresh tick from a UTC+2 server (3s of tick latency)
    fake.symbol_info_tick = lambda sym: SimpleNamespace(
        ask=1.0, bid=1.0, time=_time.time() + 2 * 3600.0 - 3.0)
    assert b.clock_offset_s == 2 * 3600.0

    # a stale tick (quiet/closed market) keeps the last good estimate
    fake.symbol_info_tick = lambda sym: SimpleNamespace(
        ask=1.0, bid=1.0, time=_time.time() + 2 * 3600.0 - 700.0)
    assert b.clock_offset_s == 2 * 3600.0
