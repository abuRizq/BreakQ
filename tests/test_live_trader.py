"""End-to-end live-trading loop on the deterministic FakeBroker.

Drives the real LiveTrader through a programmed sequence of scanner cycles and
asserts the full lifecycle: a signal becomes a MARKET entry plus a server-side
protective bracket; a stop firing is detected and finalized with OCO cleanup;
the kill switch and loss guard flatten the book; a naked position is re-armed;
and the pre-trade risk gate blocks an over-exposed entry.
"""
import pandas as pd
import pytest

from breakq.shared.config import EngineConfig
from breakq.domain.models import Signal
from breakq.domain.execution.orders import (
    OrderRequest, OrderSide, OrderType, SymbolFilters,
)
from breakq.infrastructure.broker import FakeBroker
from breakq.application.live import LiveTrader


# ── test doubles ──────────────────────────────────────────────────────────────
class _StubScanner:
    """A scanner stub that yields a programmed (signals, frames) per cycle."""
    def __init__(self, cycles):
        self._cycles = list(cycles)
        self.last_frames = {}
        self.store = None

    def scan_once(self):
        signals, frames = self._cycles.pop(0) if self._cycles else ([], {})
        self.last_frames = frames
        return signals


def _frame(close, atr, ts):
    return pd.DataFrame({"close": [close], "atr": [atr]},
                        index=pd.DatetimeIndex([pd.Timestamp(ts, tz="UTC")]))


def _signal(direction="long", entry=27000.0, stop=26460.0, sid="sig-1"):
    s = 1 if direction == "long" else -1
    targets = tuple(entry + s * r * abs(entry - stop) for r in (1, 2, 3))
    return Signal(ts=pd.Timestamp("2024-01-01", tz="UTC"), symbol="BTCUSDT",
                  timeframe="4h", strategy="breakout", direction=direction,
                  entry=entry, stop=stop, targets=targets, atr=270.0, score=80.0,
                  grade="A", signal_id=sid)


def _broker(balance=10_000):
    f = SymbolFilters("BTCUSDT", tick_size="0.10", step_size="0.001",
                      min_qty="0.001", min_notional="5")
    b = FakeBroker(balance=balance, fee_rate=0.0004, leverage=5,
                   filters={"BTCUSDT": f}, clock=lambda: 1_700_000_000_000)
    b.set_mark("BTCUSDT", 27_000.0)
    return b


def _cfg(**live_over):
    cfg = EngineConfig()
    cfg.live.leverage = 5
    cfg.live.dry_run = True
    cfg.scan.symbols = ["BTCUSDT"]
    cfg.risk.risk_per_trade = 0.01
    cfg.risk.max_position_pct = 0.5
    cfg.risk.qty_step = 0.0
    for k, v in live_over.items():
        setattr(cfg.live, k, v)
    return cfg


def _trader(broker, cfg, cycles):
    return LiveTrader(_StubScanner(cycles), broker, cfg, store=None, dry_run=True)


# ── tests ─────────────────────────────────────────────────────────────────────
def test_entry_opens_position_and_arms_serverside_bracket():
    broker = _broker()
    frames = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    trader = _trader(broker, _cfg(), [([_signal()], frames)])
    trader.step()

    snap = broker.account_snapshot()
    assert snap.position("BTCUSDT").qty == pytest.approx(0.185, abs=1e-3)
    # protective bracket on the exchange: stop + tp1 + final
    assert len(snap.open_orders) == 3
    assert any(o.type is OrderType.STOP_MARKET and o.close_position
               for o in snap.open_orders)
    assert "BTCUSDT" in trader.managed
    # the position is NOT naked
    from breakq.domain.execution.oms import Reconciler
    assert Reconciler().reconcile(snap, set(trader.managed)).clean


def test_stop_fires_and_position_is_finalized_with_oco_cleanup():
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    f2 = {"BTCUSDT": _frame(26_450, 270, "2024-01-01 04:00")}  # below the 26460 stop
    trader = _trader(broker, _cfg(), [([_signal()], f1), ([], f2)])
    trader.step()                       # enter
    assert broker.account_snapshot().live_positions()
    trader.step()                       # stop fires this cycle

    snap = broker.account_snapshot()
    assert snap.live_positions() == {}          # flat
    assert snap.open_orders == ()                # OCO siblings cancelled
    assert "BTCUSDT" not in trader.managed       # finalized
    assert snap.equity < 10_000                  # loss booked, but bounded ...
    assert snap.equity > 9_880                   # ... ~ the 1% risk budget + fees


def test_kill_switch_flattens_and_halts(tmp_path):
    ksf = tmp_path / "STOP"
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    # second cycle would normally just hold; the kill file makes it flatten
    trader = _trader(broker, _cfg(kill_switch_file=str(ksf)),
                     [([_signal()], f1), ([], f1)])
    trader.step()
    assert broker.account_snapshot().live_positions()
    ksf.write_text("stop")              # arm the kill switch
    trader.step()
    snap = broker.account_snapshot()
    assert snap.live_positions() == {}
    assert trader.halted is True


def test_naked_position_is_rearmed_on_reconcile():
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    trader = _trader(broker, _cfg(), [([_signal()], f1)])
    trader.step()
    # simulate the protective orders vanishing (e.g. manual cancel on the venue)
    broker.cancel_all("BTCUSDT")
    assert broker.open_orders("BTCUSDT") == []
    # reconcile must detect the naked position and re-arm a stop
    trader.reconcile_once()
    stops = [o for o in broker.open_orders("BTCUSDT")
             if o.type is OrderType.STOP_MARKET]
    assert len(stops) == 1


def test_risk_gate_blocks_when_gross_exposure_exceeded():
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    # gross-exposure cap of 1% of equity -> the ~50% notional entry is blocked
    trader = _trader(broker, _cfg(max_gross_exposure=0.01), [([_signal()], f1)])
    trader.step()
    assert broker.account_snapshot().live_positions() == {}
    assert "BTCUSDT" not in trader.managed


def test_loss_guard_flattens_on_daily_breach():
    broker = _broker()
    cfg = _cfg()
    cfg.risk.daily_brake.enabled = True
    cfg.risk.daily_brake.daily_halt_loss = 0.005   # halt at -0.5% on the day
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    # price drifts to 26,700: above the 26,460 stop (so the stop does NOT fire),
    # but the ~-0.55% unrealized loss trips the daily guard.
    f2 = {"BTCUSDT": _frame(26_700, 270, "2024-01-01 04:00")}
    trader = LiveTrader(_StubScanner([([_signal()], f1), ([], f2)]), broker, cfg,
                        store=None, dry_run=True)
    trader.step()
    assert broker.account_snapshot().live_positions()
    trader.step()
    assert broker.account_snapshot().live_positions() == {}   # guard flattened
    assert trader.guard.entries_blocked                        # new entries halted


def test_dry_run_never_constructs_a_live_broker():
    from breakq.infrastructure.broker import build_broker
    b = build_broker(_cfg(), dry_run=True)
    assert b.is_live is False and b.name == "fake"
