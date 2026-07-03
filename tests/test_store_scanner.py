import pandas as pd
import pytest

from breakq.shared.config import EngineConfig
from breakq.infrastructure.data import SyntheticProvider
from breakq.application.scanning import Scanner
from breakq.application.scanning.paper import PaperTrader
from breakq.domain.models import Position, Signal
from breakq.domain.signals import DonchianBreakout
from breakq.infrastructure.store import SignalStore


def _sig(ts="2024-06-01T00:00:00+00:00", score=70.0) -> Signal:
    return Signal(
        ts=pd.Timestamp(ts), symbol="BTCUSDT", timeframe="4h", strategy="breakout",
        direction="long", entry=100.0, stop=95.0, targets=(105.0, 110.0, 115.0),
        atr=2.5, score=score, grade="B", components={"trend": 0.8},
    )


def test_store_signal_roundtrip_and_cooldown(tmp_path):
    store = SignalStore(str(tmp_path / "t.db"))
    store.insert_signal(_sig())
    assert store.has_recent_signal("BTCUSDT", "breakout", "long", "2024-05-31T00:00:00+00:00")
    assert not store.has_recent_signal("BTCUSDT", "breakout", "long", "2024-06-02T00:00:00+00:00")
    assert not store.has_recent_signal("ETHUSDT", "breakout", "long", "2024-05-31T00:00:00+00:00")
    store.close()


def test_store_position_roundtrip(tmp_path):
    store = SignalStore(str(tmp_path / "t.db"))
    pos = Position(
        symbol="ETHUSDT", direction="short", qty=3.0, entry_price=2000.0,
        entry_ts=pd.Timestamp("2024-06-01", tz="UTC"), stop=2100.0,
        targets=[1900.0, 1800.0], atr=50.0, strategy="breakout", score=66.0,
        initial_qty=3.0, initial_stop=2100.0, tp1_done=True, high_water=1950.0,
        last_managed_ts=pd.Timestamp("2024-06-02", tz="UTC"),
    )
    store.save_positions([pos])
    loaded = store.load_positions()
    assert len(loaded) == 1
    got = loaded[0]
    assert got.symbol == pos.symbol
    assert got.qty == pos.qty
    assert got.tp1_done is True
    assert got.stop == pos.stop
    assert got.last_managed_ts == pos.last_managed_ts
    store.kv_set("paper_cash", "12345.5")
    assert store.kv_get("paper_cash") == "12345.5"
    store.close()


def test_scanner_scan_once_offline(tmp_path):
    cfg = EngineConfig()
    cfg.scan.provider = "synthetic"
    cfg.scan.symbols = ["ALPHA", "BETA", "GAMMA", "DELTA"]
    cfg.scan.timeframe = "1h"
    cfg.scan.lookback_bars = 420
    cfg.risk.min_score = 0.0  # accept anything that fires; firing is data-dependent
    store = SignalStore(str(tmp_path / "scan.db"))
    scanner = Scanner(
        SyntheticProvider(seed=5),
        [DonchianBreakout()],
        cfg, store=store, notifier=None,
    )
    sigs = scanner.scan_once()
    assert len(scanner.last_frames) == 4
    for sig in sigs:
        assert sig.symbol in cfg.scan.symbols
        assert sig.direction in ("long", "short")
        assert sig.risk_per_unit > 0
        # re-scan immediately: cooldown must suppress identical re-emission
    again = scanner.scan_once()
    keys = {(s.symbol, s.strategy, s.direction) for s in sigs}
    assert all((s.symbol, s.strategy, s.direction) not in keys for s in again)
    store.close()


class _BoomScanner:
    """Minimal scanner stub whose scan cycle always fails."""

    store = None

    def scan_once(self, **kwargs):
        raise RuntimeError("simulated cycle failure")


def test_paper_run_once_propagates_failure():
    """A one-shot paper cycle must surface its error, not exit 0 silently.

    The continuous loop is intentionally resilient (logs + keeps going), but a
    ``--once`` probe is a scripted/diagnostic run whose exit code must reflect a
    failed cycle so no error is swallowed.
    """
    cfg = EngineConfig()
    cfg.scan.timeframe = "1h"
    trader = PaperTrader(_BoomScanner(), cfg, store=None, initial_equity=10_000.0)
    with pytest.raises(RuntimeError, match="simulated cycle failure"):
        trader.run(once=True)


def test_scanner_run_loop_once_propagates_failure(tmp_path):
    """A one-shot scan loop must surface a failed cycle, not return silently."""
    cfg = EngineConfig()
    cfg.scan.provider = "synthetic"
    cfg.scan.symbols = ["ALPHA"]
    cfg.scan.timeframe = "1h"
    store = SignalStore(str(tmp_path / "scan.db"))
    scanner = Scanner(
        SyntheticProvider(seed=5), [DonchianBreakout()], cfg,
        store=store, notifier=None,
    )

    def _boom(**kwargs):
        raise RuntimeError("simulated scan failure")

    scanner.scan_once = _boom
    with pytest.raises(RuntimeError, match="simulated scan failure"):
        scanner.run_loop(once=True)
    store.close()
