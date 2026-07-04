"""Unit + integration tests for the shared FTMO loss guard (``LossGuard``).

The guard's decision logic used to be inline closures inside the backtester's
``run()`` and was only reachable through a full backtest.  Extracting it into
``breakq.domain.risk.loss_guard`` makes the ramp + day-rollover + trip logic
directly unit-testable, and lets the live paper trader drive the SAME component
so a funded account gets the protection the backtest is validated against.
"""
import pandas as pd
import pytest

from breakq.application.scanning.paper import PaperTrader
from breakq.domain.models import Signal
from breakq.domain.risk import LossGuard
from breakq.shared.config import DailyBrakeConfig, EngineConfig

INIT = 100_000.0


def _cfg(**brake) -> DailyBrakeConfig:
    return DailyBrakeConfig(**brake)


# ── throttle ramp ────────────────────────────────────────────────────────────

def test_throttle_off_returns_one():
    g = LossGuard(_cfg(throttle_enabled=False), INIT)
    assert g.throttle_scale(50_000.0) == 1.0


def test_throttle_ramp_endpoints_and_midpoint():
    g = LossGuard(_cfg(throttle_enabled=True, throttle_start_loss=0.03,
                       throttle_floor_loss=0.10, throttle_min_scale=0.10), INIT)
    # at / above the start loss -> full size
    assert g.throttle_scale(INIT) == 1.0                 # loss 0
    assert g.throttle_scale(98_000.0) == 1.0             # loss 2% < start
    assert g.throttle_scale(97_000.0) == pytest.approx(1.0)   # loss 3% == start
    # at / below the floor loss -> floored multiplier
    assert g.throttle_scale(90_000.0) == pytest.approx(0.10)  # loss 10% == floor
    assert g.throttle_scale(85_000.0) == pytest.approx(0.10)  # loss 15% > floor
    # midpoint (loss 6.5%): frac = (0.10-0.065)/(0.10-0.03) = 0.5
    assert g.throttle_scale(93_500.0) == pytest.approx(0.10 + 0.90 * 0.5)


def test_throttle_uses_static_base_not_initial_equity():
    # base = initial_balance when set, so a fresh underfunded account is throttled
    g = LossGuard(_cfg(throttle_enabled=True, throttle_start_loss=0.03,
                       throttle_floor_loss=0.50, throttle_min_scale=0.10,
                       initial_balance=200_000.0), INIT)
    # equity 100k vs base 200k => loss 50% == floor => min scale
    assert g.throttle_scale(INIT) == pytest.approx(0.10)


# ── static floor (permanent stop) ────────────────────────────────────────────

def test_static_floor_trips_flatten_and_stops_permanently():
    g = LossGuard(_cfg(enabled=True, static_floor_loss=0.08), INIT)
    t = pd.Timestamp("2026-01-01", tz="UTC")
    assert g.evaluate(t, 95_000.0).flatten is False      # 5% < 8% floor
    assert g.entries_blocked is False

    d = g.evaluate(t, 91_000.0)                           # 9% >= 8% floor
    assert d.flatten and d.reason == "static_floor_stop"
    assert g.entries_blocked is True
    # permanent: even if equity recovers, the run stays stopped and never re-trips
    again = g.evaluate(t, 99_000.0)
    assert again.flatten is False
    assert g.stopped is True and g.entries_blocked is True


# ── daily halt + UTC-day rollover ────────────────────────────────────────────

def test_daily_halt_fires_then_resets_next_day():
    g = LossGuard(_cfg(enabled=True, daily_halt_loss=0.03), INIT)
    d1 = pd.Timestamp("2026-01-01 00:00", tz="UTC")
    g.evaluate(d1, INIT)                                  # day open = 100k
    d = g.evaluate(pd.Timestamp("2026-01-01 06:00", tz="UTC"), 96_000.0)  # -4% intraday
    assert d.flatten and d.reason == "daily_brake_halt"
    assert g.halt_days == 1 and g.entries_blocked is True
    # still the same day: halt persists even on a deeper drop, no re-count
    g.evaluate(pd.Timestamp("2026-01-01 12:00", tz="UTC"), 95_000.0)
    assert g.halt_days == 1 and g.entries_blocked is True
    # new UTC day: halt resets, day-open carries in the prior bar's equity (95k)
    g.evaluate(pd.Timestamp("2026-01-02 00:00", tz="UTC"), 95_000.0)
    assert g.entries_blocked is False
    # -3% of the NEW 95k day-open = 92,150 -> a drop to 92k re-halts
    d2 = g.evaluate(pd.Timestamp("2026-01-02 06:00", tz="UTC"), 92_000.0)
    assert d2.reason == "daily_brake_halt" and g.halt_days == 2


def test_settle_carries_post_flatten_equity_to_next_day_open():
    g = LossGuard(_cfg(enabled=True, daily_halt_loss=0.03), INIT)
    g.evaluate(pd.Timestamp("2026-01-01 00:00", tz="UTC"), INIT)
    g.evaluate(pd.Timestamp("2026-01-01 06:00", tz="UTC"), 96_000.0)   # halt
    g.settle(96_500.0)   # book flattened slightly better than the marked equity
    # next day-open must be the settled 96.5k, so -3% = 93,605
    g.evaluate(pd.Timestamp("2026-01-02 00:00", tz="UTC"), 96_500.0)
    assert g.evaluate(pd.Timestamp("2026-01-02 06:00", tz="UTC"), 93_000.0).reason == "daily_brake_halt"


def test_entry_halt_blocks_new_entries_without_flatten():
    g = LossGuard(_cfg(enabled=True, daily_halt_loss=0.03,
                       daily_entry_halt_loss=0.02), INIT)
    assert g.brake_on is True
    g.evaluate(pd.Timestamp("2026-01-01 00:00", tz="UTC"), INIT)   # day open = 100k
    # -1% intraday: below both triggers, entries stay open
    assert g.evaluate(pd.Timestamp("2026-01-01 04:00", tz="UTC"), 99_000.0).flatten is False
    assert g.entries_blocked is False
    # -2.5% intraday: past the SOFT cutoff but short of the hard brake ->
    # NO flatten, but new entries are refused for the rest of the day
    d = g.evaluate(pd.Timestamp("2026-01-01 08:00", tz="UTC"), 97_500.0)
    assert d.flatten is False
    assert g.entries_blocked is True and g.block_reason == "daily_entry_halt"
    assert g.halted_today is False and g.halt_days == 0
    # the day keeps bleeding to -3%: the HARD brake still fires and outranks
    # the soft cutoff in the ledger vocabulary
    d2 = g.evaluate(pd.Timestamp("2026-01-01 12:00", tz="UTC"), 96_900.0)
    assert d2.flatten and d2.reason == "daily_brake_halt"
    assert g.block_reason == "daily_brake_halt"


def test_entry_halt_resets_next_day_and_survives_restart():
    g = LossGuard(_cfg(enabled=True, daily_entry_halt_loss=0.02), INIT)
    g.evaluate(pd.Timestamp("2026-01-01 00:00", tz="UTC"), INIT)
    g.evaluate(pd.Timestamp("2026-01-01 08:00", tz="UTC"), 97_500.0)   # -2.5% -> cutoff
    assert g.entries_blocked is True

    # a live restart mid-day must not forget the cutoff
    restored = LossGuard(_cfg(enabled=True, daily_entry_halt_loss=0.02), INIT)
    restored.load_state(g.state_dict())
    assert restored.entry_halted_today is True and restored.entries_blocked is True
    assert restored.block_reason == "daily_entry_halt"

    # new UTC day: the cutoff clears (day-open re-anchors on the carried equity)
    restored.evaluate(pd.Timestamp("2026-01-02 00:00", tz="UTC"), 97_500.0)
    assert restored.entries_blocked is False and restored.block_reason == ""


def test_entry_halt_default_off_is_inert():
    # daily_entry_halt_loss defaults to 0.0: an intraday bleed short of the hard
    # brake must not block entries (byte-for-byte legacy behaviour)
    g = LossGuard(_cfg(enabled=True, daily_halt_loss=0.03), INIT)
    g.evaluate(pd.Timestamp("2026-01-01 00:00", tz="UTC"), INIT)
    g.evaluate(pd.Timestamp("2026-01-01 08:00", tz="UTC"), 97_500.0)   # -2.5%
    assert g.entries_blocked is False and g.entry_halted_today is False
    assert "entry_halted_today" in g.state_dict()


def test_disabled_guard_is_inert():
    g = LossGuard(_cfg(enabled=False, static_floor_loss=0.01, daily_halt_loss=0.01), INIT)
    assert g.brake_on is False
    assert g.evaluate(pd.Timestamp("2026-01-01", tz="UTC"), 1.0).flatten is False
    assert g.entries_blocked is False


def test_state_roundtrip_survives_restart():
    g = LossGuard(_cfg(enabled=True, static_floor_loss=0.08, daily_halt_loss=0.03), INIT)
    g.evaluate(pd.Timestamp("2026-01-01 00:00", tz="UTC"), INIT)
    g.evaluate(pd.Timestamp("2026-01-01 06:00", tz="UTC"), 91_000.0)   # static stop
    snap = g.state_dict()

    restored = LossGuard(_cfg(enabled=True, static_floor_loss=0.08, daily_halt_loss=0.03), INIT)
    restored.load_state(snap)
    assert restored.stopped is True and restored.entries_blocked is True
    assert restored.halt_days == g.halt_days


# ── live paper-trader wiring ─────────────────────────────────────────────────

class _StubScanner:
    """Minimal scanner stub feeding fixed frames + signals into the paper trader."""
    store = None

    def __init__(self, frames, signals):
        self._frames = frames
        self._signals = signals
        self.last_frames = frames

    def scan_once(self):
        self.last_frames = self._frames
        return list(self._signals)


def _frames_and_signal():
    idx = pd.date_range("2026-01-01", periods=3, freq="1h", tz="UTC")
    df = pd.DataFrame({
        "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
        "volume": 1000.0, "atr": 2.0,
    }, index=idx)
    sig = Signal(ts=idx[-1], symbol="ALPHA", timeframe="1h", strategy="breakout",
                 direction="long", entry=100.0, stop=90.0, targets=(110.0, 120.0),
                 atr=2.0, score=80.0, grade="A", signal_id="s1")
    return {"ALPHA": df}, [sig]


def _paper_cfg():
    cfg = EngineConfig()
    cfg.scan.timeframe = "1h"
    cfg.risk.min_score = 0.0
    cfg.risk.risk_per_trade = 0.01
    return cfg


def test_paper_opens_a_position_by_default():
    frames, signals = _frames_and_signal()
    trader = PaperTrader(_StubScanner(frames, signals), _paper_cfg(), initial_equity=INIT)
    trader.step()
    assert len(trader.portfolio.positions) == 1


def test_paper_throttle_shrinks_order_size():
    frames, signals = _frames_and_signal()
    base = PaperTrader(_StubScanner(frames, signals), _paper_cfg(), initial_equity=INIT)
    base.step()
    base_qty = next(iter(base.portfolio.positions.values())).qty

    cfg = _paper_cfg()
    cfg.risk.daily_brake.enabled = True
    cfg.risk.daily_brake.initial_balance = 200_000.0   # account starts 50% below base
    cfg.risk.daily_brake.throttle_enabled = True
    cfg.risk.daily_brake.throttle_start_loss = 0.03
    cfg.risk.daily_brake.throttle_floor_loss = 0.50
    cfg.risk.daily_brake.throttle_min_scale = 0.10
    thr = PaperTrader(_StubScanner(frames, signals), cfg, initial_equity=INIT)
    thr.step()
    thr_qty = next(iter(thr.portfolio.positions.values())).qty
    assert thr_qty < base_qty


def test_paper_stopped_guard_blocks_new_entries():
    frames, signals = _frames_and_signal()
    cfg = _paper_cfg()
    cfg.risk.daily_brake.enabled = True
    cfg.risk.daily_brake.static_floor_loss = 0.10
    trader = PaperTrader(_StubScanner(frames, signals), cfg, initial_equity=INIT)
    trader.guard.stopped = True   # a prior permanent static-floor stop
    trader.step()
    assert len(trader.portfolio.positions) == 0


def test_paper_flatten_closes_the_book():
    frames, signals = _frames_and_signal()
    trader = PaperTrader(_StubScanner(frames, signals), _paper_cfg(), initial_equity=INIT)
    trader.step()
    assert len(trader.portfolio.positions) == 1
    trader._flatten({"ALPHA": 100.0}, frames, frames["ALPHA"].index[-1])
    assert len(trader.portfolio.positions) == 0
    assert trader.portfolio.trades[-1].reason == "daily_brake"
