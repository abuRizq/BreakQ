"""End-to-end live-trading loop on the deterministic FakeBroker.

Drives the real LiveTrader through a programmed sequence of scanner cycles and
asserts the full lifecycle: a signal becomes a MARKET entry plus a server-side
protective bracket; a stop firing is detected and finalized with OCO cleanup;
the kill switch and loss guard flatten the book; a naked position is re-armed;
and the pre-trade risk gate blocks an over-exposed entry.
"""
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from breakq.shared.config import EngineConfig
from breakq.domain.models import Signal
from breakq.domain.execution.orders import (
    OrderRequest, OrderSide, OrderType, SymbolFilters,
)
from breakq.infrastructure.broker import FakeBroker
from breakq.application.live import LiveTrader

# A deterministic "now" living shortly after the programmed frames' bar close
# (2024-01-01 00:00 + 4h), so the stale-signal gate and the loss guard see a
# fresh signal and a single trading day.
_NOW = datetime(2024, 1, 1, 4, 30, tzinfo=timezone.utc)


# ── test doubles ──────────────────────────────────────────────────────────────
class _StubScanner:
    """A scanner stub that yields a programmed (signals, frames) per cycle."""
    def __init__(self, cycles):
        self._cycles = list(cycles)
        self.last_frames = {}
        self.store = None

    def scan_once(self, sync_to_bar=False):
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
    return LiveTrader(_StubScanner(cycles), broker, cfg, store=None, dry_run=True,
                      clock=lambda: _NOW)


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
                        store=None, dry_run=True, clock=lambda: _NOW)
    trader.step()
    assert broker.account_snapshot().live_positions()
    trader.step()
    assert broker.account_snapshot().live_positions() == {}   # guard flattened
    assert trader.guard.entries_blocked                        # new entries halted


def test_dry_run_never_constructs_a_live_broker():
    from breakq.infrastructure.broker import build_broker
    b = build_broker(_cfg(), dry_run=True)
    assert b.is_live is False and b.name == "fake"


# ── manage-only cycles (bar-aligned cadence) ──────────────────────────────────
def _forbid_scanning(trader):
    """A manage cycle must NEVER scan — make any scan attempt fail the test."""
    def _boom(*a, **k):
        raise AssertionError("manage cycle attempted a scan")
    trader.scanner.scan_once = _boom


def test_manage_cycle_finalizes_a_venue_fill_without_scanning():
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    trader = _trader(broker, _cfg(), [([_signal()], f1)])
    trader.step()                                   # full cycle: enter + bracket
    assert broker.account_snapshot().live_positions()

    # The VENUE fills the protective stop between bar closes...
    broker.settle_marks({"BTCUSDT": 26_400.0})
    # ...and the next manage sweep (no scan!) detects and finalizes it.
    _forbid_scanning(trader)
    trader.step(manage_only=True)
    snap = broker.account_snapshot()
    assert snap.live_positions() == {}
    assert snap.open_orders == ()                   # OCO siblings cancelled
    assert "BTCUSDT" not in trader.managed


def test_manage_cycle_trips_the_loss_guard_on_real_equity():
    broker = _broker()
    cfg = _cfg()
    cfg.risk.daily_brake.enabled = True
    cfg.risk.daily_brake.daily_halt_loss = 0.005
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    trader = LiveTrader(_StubScanner([([_signal()], f1)]), broker, cfg,
                        store=None, dry_run=True, clock=lambda: _NOW)
    trader.step()
    assert broker.account_snapshot().live_positions()

    # equity bleeds intrabar (above the stop, so no venue fill) — the manage
    # sweep sees the real marked equity and trips the daily line within one
    # sweep interval instead of waiting for the next bar close.
    broker.set_mark("BTCUSDT", 26_700.0)
    _forbid_scanning(trader)
    trader.step(manage_only=True)
    assert broker.account_snapshot().live_positions() == {}
    assert trader.guard.entries_blocked


def test_manage_cycle_honors_the_kill_switch(tmp_path):
    ksf = tmp_path / "STOP"
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    trader = _trader(broker, _cfg(kill_switch_file=str(ksf)), [([_signal()], f1)])
    trader.step()
    ksf.write_text("stop")
    _forbid_scanning(trader)
    trader.step(manage_only=True)
    assert broker.account_snapshot().live_positions() == {}
    assert trader.halted is True


# ── stale-signal entry gate ───────────────────────────────────────────────────
def test_stale_signal_is_refused():
    """A restart hours into the bar must not market-chase an old breakout: the
    signal's bar closed 04:00; at 08:00 (1 bar late > 0.75-bar window) the
    entry is refused."""
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    late = datetime(2024, 1, 1, 8, 0, tzinfo=timezone.utc)
    trader = LiveTrader(_StubScanner([([_signal()], f1)]), broker, _cfg(),
                        store=None, dry_run=True, clock=lambda: late)
    trader.step()
    assert broker.account_snapshot().live_positions() == {}
    assert "BTCUSDT" not in trader.managed


def test_run_loop_interleaves_manage_sweeps_between_bar_closes(tmp_path, monkeypatch):
    """The continuous loop: a startup FULL cycle, then manage sweeps every 60s
    until the next bar close.  Driven on a fake clock (the patched sleep just
    advances it); the kill switch ends the loop through a manage sweep."""
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    ksf = tmp_path / "STOP"
    cfg = _cfg(kill_switch_file=str(ksf), manage_poll_seconds=60)
    state = {"now": _NOW}
    trader = LiveTrader(_StubScanner([([_signal()], f1)]), broker, cfg,
                        store=None, dry_run=True, clock=lambda: state["now"])

    wakes = []

    def _fake_sleep_until(when):
        state["now"] = when
        wakes.append(when)
        if len(wakes) >= 3:
            ksf.write_text("stop")      # end the loop via the kill switch

    monkeypatch.setattr("breakq.application.live.trader.sleep_until",
                        _fake_sleep_until)
    trader.run()

    assert trader.halted is True
    assert broker.account_snapshot().live_positions() == {}    # kill flattened
    # the startup cycle entered; the interleaved wakes are 60s manage sweeps
    # (the next 4h close at 08:00:10 is far away)
    assert trader._cycle == 1 and trader._manage_cycles >= 2
    assert (wakes[1] - wakes[0]).total_seconds() == pytest.approx(60.0)


def test_stale_gate_can_be_disabled():
    broker = _broker()
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    late = datetime(2024, 1, 1, 8, 0, tzinfo=timezone.utc)
    trader = LiveTrader(_StubScanner([([_signal()], f1)]), broker,
                        _cfg(max_signal_age_bars=0.0),
                        store=None, dry_run=True, clock=lambda: late)
    trader.step()
    assert broker.account_snapshot().live_positions()


def test_guard_day_anchors_on_the_venue_clock_not_the_feed_clock():
    """The hybrid signal-feed book scans binance (UTC) bars but FTMO resets its
    daily loss line at SERVER midnight (UTC+2/+3): the loss guard's day must
    roll on the broker's clock, while staleness/bar math stays on the feed's.
    22:30 UTC on a UTC+2 venue is already 00:30 of the NEXT venue day."""
    broker = _broker()
    broker.clock_offset_s = 7200.0   # a UTC+2 venue (the port default is None)
    at = datetime(2024, 1, 1, 22, 30, tzinfo=timezone.utc)
    trader = LiveTrader(_StubScanner([([], {})]), broker, _cfg(),
                        store=None, dry_run=True, clock=lambda: at)
    assert trader._venue_now() == datetime(2024, 1, 2, 0, 30, tzinfo=timezone.utc)
    assert trader._provider_now() == at    # the feed clock is untouched


def test_guard_falls_back_to_the_provider_clock_without_a_venue_estimate():
    """A broker with no venue-clock opinion (FakeBroker in dry-run, or MT5
    before its first good tick) defers to the provider clock, keeping every
    single-venue book byte-for-byte unchanged."""
    broker = _broker()
    assert broker.clock_offset_s is None   # the Broker port default
    trader = _trader(broker, _cfg(), [([], {})])
    trader.scanner.provider = type("_P", (), {"clock_offset_s": 3600.0})()
    assert trader._venue_now() == trader._provider_now()
    assert trader._venue_now() == _NOW + timedelta(hours=1)


# ── hedging by-price TP1 (the portfolio campaign's live-fidelity path) ────────
def _frame_hl(close, high, low, atr, ts):
    return pd.DataFrame({"close": [close], "high": [high], "low": [low],
                         "atr": [atr]},
                        index=pd.DatetimeIndex([pd.Timestamp(ts, tz="UTC")]))


def test_hedging_tp1_banks_by_price_and_moves_stop_to_breakeven():
    """On a hedging venue (no resting reduce-only TP1) the trader must bank
    tp1_fraction of the initial qty when a closed bar touches the TP1 level,
    then ratchet the stop to breakeven — the simulator's exact structure."""
    broker = _broker()
    broker.hedging = True                     # flag the venue as hedging
    cfg = _cfg()
    cfg.execution.tp1_fraction = 0.5
    cfg.execution.breakeven_after_tp1 = True
    sig = _signal()                           # entry 27000, T1 = 27540
    f1 = {"BTCUSDT": _frame_hl(27_000, 27_050, 26_900, 270, "2024-01-01 00:00")}
    # bar HIGH pierces the 27540 TP1 while the close stays below it (so the
    # fake exchange's resting orders do not settle at the mark)
    f2 = {"BTCUSDT": _frame_hl(27_400, 27_600, 27_300, 270, "2024-01-01 04:00")}
    events = []
    trader = LiveTrader(_StubScanner([([sig], f1), ([], f2)]), broker, cfg,
                        store=None, dry_run=True, clock=lambda: _NOW,
                        events=events.append)
    trader.step()
    qty0 = abs(broker.account_snapshot().position("BTCUSDT").qty)
    assert qty0 > 0

    trader.step()
    pos = broker.account_snapshot().position("BTCUSDT")
    assert abs(pos.qty) == pytest.approx(qty0 * 0.5, rel=0.01)
    meta = trader.managed["BTCUSDT"]
    assert meta["tp1_banked"] and meta["tp1_done"]
    # breakeven ratchet: the tracked stop moved up to the entry price
    assert meta["stop"] == pytest.approx(27_000.0, abs=1.0)
    assert any("TP1 banked" in str(e) for e in events)


def test_netting_venue_keeps_resting_tp1_path_unchanged():
    """Without the hedging flag the by-price path must stay inert (the venue's
    resting TP1 limit is authoritative there)."""
    broker = _broker()                        # FakeBroker: netting-style
    cfg = _cfg()
    cfg.execution.tp1_fraction = 0.5
    sig = _signal()
    f1 = {"BTCUSDT": _frame_hl(27_000, 27_050, 26_900, 270, "2024-01-01 00:00")}
    f2 = {"BTCUSDT": _frame_hl(27_400, 27_600, 27_300, 270, "2024-01-01 04:00")}
    trader = LiveTrader(_StubScanner([([sig], f1), ([], f2)]), broker, cfg,
                        store=None, dry_run=True, clock=lambda: _NOW)
    trader.step()
    qty0 = abs(broker.account_snapshot().position("BTCUSDT").qty)
    trader.step()
    # no by-price bank happened; qty unchanged (marks never reached the level)
    assert abs(broker.account_snapshot().position("BTCUSDT").qty) == qty0
    assert not trader.managed["BTCUSDT"].get("tp1_banked")
