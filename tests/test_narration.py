"""The narrative-intelligence layer: gate diagnostics + the analyst journal.

Three concerns, in order of importance:

1. **Diagnostic honesty** — ``Strategy.explain()`` must agree with
   ``Strategy.compute()`` bit-for-bit: the conjunction of the scalar gate
   checks at bar *i* equals the vectorized mask at *i*, on every bar, for
   every strategy, in both directions (including NaN-laden warm-up bars).
   A narration layer that disagrees with the engine would be worse than the
   dry lines it replaces.
2. **Arithmetic honesty** — the narrated equations (score composition,
   position sizing) must reproduce the engine's actual numbers.
3. **Wiring** — the scanner records a diagnosis for every evaluated setup,
   and the LiveTrader journals through the events sink (with the legacy dry
   lines still available when narration is off).
"""
import numpy as np
import pandas as pd
import pytest

from conftest import make_breakout_df, make_meanrev_df

from breakq.shared.config import EngineConfig, DEFAULT_SCORE_WEIGHTS
from breakq.domain.models import Signal
from breakq.domain.narration import (
    BELOW_MIN_SCORE, QUALIFIED, REJECTED,
    GateCheck, MarketAnalyst, ScanDiagnostics, SetupDiagnosis,
)
from breakq.domain.risk import position_size
from breakq.domain.signals import enrich
from breakq.domain.signals.breakout import DonchianBreakout
from breakq.domain.signals.meanreversion import MeanReversion
from breakq.domain.execution.orders import SymbolFilters
from breakq.application.scanning.scanner import Scanner
from breakq.application.live import LiveTrader
from breakq.infrastructure.broker import FakeBroker


# ── helpers ───────────────────────────────────────────────────────────────────
def _random_walk_df(n: int = 400, seed: int = 3) -> pd.DataFrame:
    """A volatile random walk that exercises many gate branches (breaks that
    aren't fresh, ADX rising/falling, band pierces with/without RSI, ...)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, n)))
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.01, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.01, n))
    volume = 1000.0 * np.exp(rng.normal(0.0, 0.5, n))
    return pd.DataFrame({"open": open_, "high": high, "low": low,
                         "close": close, "volume": volume}, index=idx)


def _assert_explain_matches_mask(strat, df):
    fdf = enrich(df.copy())
    long_mask, short_mask, sdf = strat.compute(fdf)
    for direction, mask in (("long", long_mask), ("short", short_mask)):
        for i in range(len(sdf)):
            checks = strat.explain(sdf, i, direction)
            assert checks, f"{strat.name} returned no checks at bar {i}"
            verdict = all(c.passed for c in checks)
            assert verdict == bool(mask.iloc[i]), (
                f"{strat.name} {direction} bar {i}: explain() says {verdict} "
                f"but the mask says {bool(mask.iloc[i])} — "
                f"{[(c.name, c.passed) for c in checks]}")


class _FrameProvider:
    calendar = "24/7"

    def __init__(self, df):
        self.df = df

    def fetch_ohlcv(self, symbol, timeframe, limit):  # noqa: ARG002
        return self.df


def _fresh(df: pd.DataFrame) -> pd.DataFrame:
    # Stamp the window so the LAST row is the newest CLOSED 1h bar (open one
    # hour before the current boundary) — a bar opening at the current hour is
    # still forming, and the scanner's candle-hygiene gate rightly drops it.
    end = pd.Timestamp.now(tz="UTC").floor("1h") - pd.Timedelta(hours=1)
    df = df.copy()
    df.index = pd.date_range(end=end, periods=len(df), freq="1h")
    return df


# ── 1) diagnostic honesty: explain() == compute() ─────────────────────────────
@pytest.mark.parametrize("params", [
    {},                                                    # production defaults
    {"adx_min": 0, "vol_z_min": 0.0, "max_width_atr": 3.5},  # permissive: many fires
    {"use_trend_filter": False},
])
def test_breakout_explain_matches_mask_everywhere(params):
    _assert_explain_matches_mask(DonchianBreakout(dict(params)),
                                 _random_walk_df())
    _assert_explain_matches_mask(DonchianBreakout(dict(params)),
                                 make_breakout_df())


@pytest.mark.parametrize("params", [
    {},
    {"bb_k": 1.0, "rsi_oversold": 60.0, "rsi_overbought": 40.0,
     "adx_max": 99.0, "max_stretch_atr": 1.5},               # permissive
    {"use_trend_filter": False},
])
def test_meanreversion_explain_matches_mask_everywhere(params):
    _assert_explain_matches_mask(MeanReversion(dict(params)), _random_walk_df())
    _assert_explain_matches_mask(MeanReversion(dict(params)), make_meanrev_df())
    _assert_explain_matches_mask(MeanReversion(dict(params)),
                                 make_meanrev_df(direction="up"))


def test_explain_carries_numbers_and_prose():
    """Each check must explain itself: a label, the observed numbers in the
    detail text, and value/threshold where the gate is scalar."""
    strat = DonchianBreakout({})
    fdf = enrich(make_breakout_df())
    _, _, sdf = strat.compute(fdf)
    checks = strat.explain(sdf, len(sdf) - 1, "long")
    by_name = {c.name: c for c in checks}
    assert {"channel_break", "fresh", "adx", "volume", "width", "trend"} \
        <= set(by_name)
    ch = by_name["channel_break"]
    assert ch.value is not None and ch.threshold is not None
    # the detail carries the actual close, formatted
    assert f"{float(sdf['close'].iloc[-1]):,.6g}" in ch.detail
    assert all(c.detail for c in checks)


# ── 2) arithmetic honesty: the narrated equations reproduce the engine ────────
def _signal(entry=27_000.0, stop=26_460.0, score=71.3):
    comps = {"trend": 0.86, "velocity": 0.55, "volume": 0.71,
             "quality": 0.93, "structure": 0.66, "rs": 0.81}
    # recompute the true composite so the test signal is self-consistent
    num = sum(DEFAULT_SCORE_WEIGHTS[k] * v for k, v in comps.items())
    den = sum(DEFAULT_SCORE_WEIGHTS[k] for k in comps)
    score = 100.0 * num / den
    return Signal(ts=pd.Timestamp("2024-01-01", tz="UTC"), symbol="BTCUSDT",
                  timeframe="4h", strategy="breakout", direction="long",
                  entry=entry, stop=stop,
                  targets=(27_540.0, 28_080.0, 28_620.0), atr=270.0,
                  score=score, grade="B", components=comps, signal_id="sig-1")


def test_signal_case_score_equation_matches_composite():
    cfg = EngineConfig()
    sig = _signal()
    text = MarketAnalyst().signal_case(sig, weights=cfg.score_weights,
                                       risk_cfg=cfg.risk)
    assert f"composite score {sig.score:.1f}" in text
    assert f"= {sig.score:.1f}" in text        # the rendered equation result
    assert "Σ(wᵢ·cᵢ)/Σwᵢ" in text
    assert f"stop = entry − R = {sig.stop:,.6g}" in text


def test_sizing_walkthrough_matches_position_size():
    cfg = EngineConfig()
    cfg.risk.risk_per_trade = 0.01
    cfg.risk.max_position_pct = 0.25
    sig = _signal()
    equity = 10_000.0
    qty = position_size(equity, sig.entry, sig.stop, cfg.risk)
    text = MarketAnalyst().sizing_walkthrough(
        sig, equity=equity, risk_cfg=cfg.risk, scale=1.0,
        plan_qty=qty, notional=qty * sig.entry, leverage=3.0,
        available_margin=equity)
    assert f"risk budget = equity {equity:,.2f}" in text
    assert f"= {equity * cfg.risk.risk_per_trade:,.2f}" in text
    assert f"final qty (venue lot-rounded) = {qty:,.6g}" in text
    # with a 540-point stop the 1% budget qty (0.185) is far below the 25%
    # notional cap (0.0925... no: cap = 2500/27000 = 0.0926 < 0.185) -> cap binds
    assert "cap binds" in text


def test_scan_brief_collapses_when_assessment_unchanged():
    analyst = MarketAnalyst()
    cfg = EngineConfig()
    diag = ScanDiagnostics(
        timeframe="4h", bar_ts="2026-07-03 08:00", universe=("BTCUSDT",),
        snapshots={"BTCUSDT": {"close": 100.0, "ema_trend": 90.0, "adx": 20.0,
                               "rsi": 50.0, "vol_z": 0.5, "atr": 2.0}},
        diagnoses=[SetupDiagnosis(
            "BTCUSDT", "breakout", "long", REJECTED,
            checks=[GateCheck("volume", "volume surge", False,
                              "volume z-score 0.50 < 1.50", 0.5, 1.5)])])
    first = analyst.scan_brief(1, diag, [], weights=cfg.score_weights,
                               risk_cfg=cfg.risk)
    assert "NO QUALIFYING SETUPS" in first
    assert "volume z-score 0.50 < 1.50" in first
    second = analyst.scan_brief(2, diag, [], weights=cfg.score_weights,
                                risk_cfg=cfg.risk)
    assert "verdict unchanged" in second
    assert len(second.splitlines()) == 1


# ── 3) wiring: scanner records a diagnosis for every evaluated setup ──────────
def _scan_cfg(**risk_over) -> EngineConfig:
    cfg = EngineConfig()
    cfg.scan.symbols = ["TESTUSDT"]
    cfg.scan.timeframe = "1h"
    cfg.risk.min_score = 0.0
    for k, v in risk_over.items():
        setattr(cfg.risk, k, v)
    return cfg


def test_scanner_diagnoses_qualified_and_rejected():
    strat = DonchianBreakout({"adx_min": 0, "vol_z_min": 2.0})
    scanner = Scanner(_FrameProvider(_fresh(make_breakout_df())), [strat],
                      _scan_cfg())
    sigs = scanner.scan_once()
    assert len(sigs) == 1
    diag = scanner.last_diagnostics
    assert diag is not None and diag.bar_ts is not None
    outcomes = {(d.direction): d.outcome for d in diag.diagnoses}
    assert outcomes["long"] == QUALIFIED
    assert outcomes["short"] == REJECTED
    q = next(d for d in diag.diagnoses if d.outcome == QUALIFIED)
    assert q.checks and all(c.passed for c in q.checks)
    assert q.score == pytest.approx(sigs[0].score)
    r = next(d for d in diag.diagnoses if d.outcome == REJECTED)
    assert r.failed  # the short must name its blockers
    assert "TESTUSDT" in diag.snapshots
    assert diag.snapshots["TESTUSDT"]["close"] == pytest.approx(
        float(_fresh(make_breakout_df())["close"].iloc[-1]))


def test_scanner_diagnoses_below_min_score():
    strat = DonchianBreakout({"adx_min": 0, "vol_z_min": 2.0})
    scanner = Scanner(_FrameProvider(_fresh(make_breakout_df())), [strat],
                      _scan_cfg(min_score=99.0))
    assert scanner.scan_once() == []
    diag = scanner.last_diagnostics
    weak = diag.by_outcome(BELOW_MIN_SCORE)
    assert len(weak) == 1 and weak[0].direction == "long"
    assert weak[0].score is not None and weak[0].score < 99.0


def test_scanner_records_skips_with_reasons():
    stale = make_breakout_df()  # index ends 2024 -> stale vs now
    scanner = Scanner(_FrameProvider(stale), [DonchianBreakout({})], _scan_cfg())
    assert scanner.scan_once() == []
    diag = scanner.last_diagnostics
    assert "TESTUSDT" in diag.skipped
    assert "stale" in diag.skipped["TESTUSDT"]


def test_scanner_diagnostics_can_be_disabled():
    strat = DonchianBreakout({"adx_min": 0, "vol_z_min": 2.0})
    scanner = Scanner(_FrameProvider(_fresh(make_breakout_df())), [strat],
                      _scan_cfg(), collect_diagnostics=False)
    sigs = scanner.scan_once()
    assert len(sigs) == 1               # behavior unchanged
    assert scanner.last_diagnostics is None


# ── 4) wiring: the LiveTrader journal ─────────────────────────────────────────
# A deterministic "now" shortly after the programmed 2024-01-01 00:00 4h bar
# closes, so the trader's stale-signal gate sees the signals as fresh.
_NOW = pd.Timestamp("2024-01-01 04:30", tz="UTC").to_pydatetime()


class _StubScanner:
    def __init__(self, cycles, diagnostics=None):
        self._cycles = list(cycles)
        self.last_frames = {}
        self.last_diagnostics = diagnostics
        self.store = None

    def scan_once(self):
        signals, frames = self._cycles.pop(0) if self._cycles else ([], {})
        self.last_frames = frames
        return signals


def _frame(close, atr, ts):
    return pd.DataFrame({"close": [close], "atr": [atr]},
                        index=pd.DatetimeIndex([pd.Timestamp(ts, tz="UTC")]))


def _broker(balance=10_000):
    f = SymbolFilters("BTCUSDT", tick_size="0.10", step_size="0.001",
                      min_qty="0.001", min_notional="5")
    b = FakeBroker(balance=balance, fee_rate=0.0004, leverage=5,
                   filters={"BTCUSDT": f}, clock=lambda: 1_700_000_000_000)
    b.set_mark("BTCUSDT", 27_000.0)
    return b


def _live_cfg(**live_over):
    cfg = EngineConfig()
    cfg.live.leverage = 5
    cfg.live.dry_run = True
    cfg.scan.symbols = ["BTCUSDT"]
    for k, v in live_over.items():
        setattr(cfg.live, k, v)
    return cfg


def _no_setup_diag():
    return ScanDiagnostics(
        timeframe="4h", bar_ts="2024-01-01 00:00", universe=("BTCUSDT",),
        snapshots={"BTCUSDT": {"close": 27_000.0, "ema_trend": 26_000.0,
                               "adx": 22.0, "rsi": 55.0, "vol_z": 0.4,
                               "atr": 270.0}},
        diagnoses=[SetupDiagnosis(
            "BTCUSDT", "breakout", "long", REJECTED,
            checks=[GateCheck("volume", "volume surge", False,
                              "volume z-score 0.40 < 1.50: no participation "
                              "surge — a breakout without volume is suspect",
                              0.4, 1.5)])])


def test_live_journal_narrates_rejections_through_events_sink():
    frames = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    lines = []
    trader = LiveTrader(_StubScanner([([], frames)], _no_setup_diag()),
                        _broker(), _live_cfg(), store=None,
                        events=lines.append, dry_run=True)
    trader.step()
    text = "\n".join(lines)
    assert "NO QUALIFYING SETUPS" in text
    assert "volume z-score 0.40 < 1.50" in text          # the actual reason
    assert "market posture" in text
    assert "cycle 1 wrap" in text                        # narrated heartbeat
    assert "no qualifying setups across" not in text     # dry line replaced


def test_live_journal_narrates_sizing_on_entry():
    sig = Signal(ts=pd.Timestamp("2024-01-01", tz="UTC"), symbol="BTCUSDT",
                 timeframe="4h", strategy="breakout", direction="long",
                 entry=27_000.0, stop=26_460.0,
                 targets=(27_540.0, 28_080.0, 28_620.0), atr=270.0,
                 score=80.0, grade="A",
                 components={"trend": 0.9, "velocity": 0.7, "volume": 0.8,
                             "quality": 0.9, "structure": 0.7, "rs": 0.8},
                 signal_id="sig-1")
    frames = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    lines = []
    trader = LiveTrader(_StubScanner([([sig], frames)], _no_setup_diag()),
                        _broker(), _live_cfg(), store=None,
                        events=lines.append, dry_run=True, clock=lambda: _NOW)
    trader.step()
    text = "\n".join(lines)
    assert "SIGNAL BTCUSDT long" in text                 # the case for the trade
    assert "sizing BTCUSDT long — the arithmetic" in text
    assert "risk budget = equity" in text
    # the narrated final qty is the ACTUAL broker position
    pos = trader.broker.account_snapshot().position("BTCUSDT")
    assert f"final qty (venue lot-rounded) = {pos.qty:,.6g}" in text


def test_live_journal_narrates_loss_guard_trip():
    cfg = _live_cfg()
    cfg.risk.max_position_pct = 0.5   # size the loss to pierce the daily line
    cfg.risk.daily_brake.enabled = True
    cfg.risk.daily_brake.daily_halt_loss = 0.005
    sig = Signal(ts=pd.Timestamp("2024-01-01", tz="UTC"), symbol="BTCUSDT",
                 timeframe="4h", strategy="breakout", direction="long",
                 entry=27_000.0, stop=26_460.0,
                 targets=(27_540.0,), atr=270.0, score=80.0, grade="A",
                 signal_id="sig-1")
    f1 = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    f2 = {"BTCUSDT": _frame(26_700, 270, "2024-01-01 04:00")}
    lines = []
    trader = LiveTrader(_StubScanner([([sig], f1), ([], f2)], _no_setup_diag()),
                        _broker(), cfg, store=None, events=lines.append,
                        dry_run=True, clock=lambda: _NOW)
    trader.step()
    trader.step()
    text = "\n".join(lines)
    assert "LOSS GUARD TRIPPED — daily_brake_halt" in text
    assert "below today's opening" in text
    assert trader.guard.entries_blocked


def test_narration_off_keeps_legacy_dry_lines():
    frames = {"BTCUSDT": _frame(27_000, 270, "2024-01-01 00:00")}
    lines = []
    cfg = _live_cfg(narration=False)
    trader = LiveTrader(_StubScanner([([], frames)], _no_setup_diag()),
                        _broker(), cfg, store=None, events=lines.append,
                        dry_run=True)
    trader.step()
    text = "\n".join(lines)
    assert "no qualifying setups across 1 symbol(s)" in text
    assert "NO QUALIFYING SETUPS" not in text


def test_stub_scanner_without_diagnostics_falls_back_to_dry_lines():
    class _Bare:
        last_frames = {}
        store = None
        def scan_once(self):
            self.last_frames = {"BTCUSDT": _frame(27_000, 270,
                                                  "2024-01-01 00:00")}
            return []
    lines = []
    trader = LiveTrader(_Bare(), _broker(), _live_cfg(), store=None,
                        events=lines.append, dry_run=True)
    trader.step()
    assert any("no qualifying setups across" in ln for ln in lines)
