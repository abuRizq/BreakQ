import math

import pytest

from breakq.backtest import Backtester
from breakq.config import EngineConfig
from breakq.data import SyntheticProvider
from breakq.signals import DonchianBreakout, MomentumPullback, SqueezeBreakout

SYMBOLS = ["ALPHA", "BETA", "GAMMA"]
VALID_REASONS = {"stop", "stop_gap", "tp1", "target", "end_of_data"}


def _run(seed: int = 11, bars: int = 2200, min_score: float = 40.0):
    provider = SyntheticProvider(seed=seed)
    data = {sym: provider.fetch_ohlcv(sym, "1h", limit=bars) for sym in SYMBOLS}
    cfg = EngineConfig()
    cfg.risk.min_score = min_score
    strategies = [DonchianBreakout(), SqueezeBreakout(), MomentumPullback()]
    return Backtester(strategies, cfg, calendar="crypto").run(data, "1h"), cfg


def test_backtest_end_to_end_invariants():
    result, cfg = _run()
    eq = result.equity

    assert len(eq) > 0
    assert not eq.isna().any()
    assert eq.iloc[0] == pytest.approx(cfg.backtest.initial_equity)
    assert result.signals_total > 0, "synthetic regimes should produce signals"
    assert len(result.trades) >= 1

    # accounting identity: final equity = initial + sum of net trade pnl
    total_pnl = sum(t.pnl for t in result.trades)
    assert eq.iloc[-1] == pytest.approx(cfg.backtest.initial_equity + total_pnl, rel=1e-9)

    for t in result.trades:
        assert t.entry_ts <= t.exit_ts
        assert t.qty > 0
        assert t.reason in VALID_REASONS
        assert math.isfinite(t.pnl) and math.isfinite(t.r_multiple)
        # initial risk distance is respected: a loss beyond ~-2R would mean
        # the simulator ignored a stop (gaps + slippage explain modest excess)
        assert t.r_multiple > -2.0

    m = result.metrics
    for key in ("sharpe", "max_drawdown", "win_rate", "profit_factor", "trades"):
        assert key in m
    assert m["max_drawdown"] <= 0.0


def test_backtest_is_deterministic():
    r1, _ = _run(seed=23, bars=1500)
    r2, _ = _run(seed=23, bars=1500)
    assert r1.equity.iloc[-1] == r2.equity.iloc[-1]
    assert len(r1.trades) == len(r2.trades)


def test_no_signals_before_warmup():
    result, cfg = _run()
    if not result.trades:
        return
    first_allowed = min(
        SyntheticProvider(seed=11).fetch_ohlcv(s, "1h", limit=2200).index[cfg.backtest.warmup_bars]
        for s in SYMBOLS
    )
    assert min(t.entry_ts for t in result.trades) >= first_allowed


def test_max_open_positions_respected():
    result, cfg = _run()
    # reconstruct concurrency from the trade intervals
    events = []
    for t in result.trades:
        events.append((t.entry_ts, 1))
        events.append((t.exit_ts, -1))
    events.sort(key=lambda e: (e[0], e[1]))
    open_now = peak = 0
    for _, delta in events:
        open_now += delta
        peak = max(peak, open_now)
    assert peak <= cfg.risk.max_open_positions
