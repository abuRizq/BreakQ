import math

import pytest

from breakq.application.backtest import Backtester
from breakq.shared.config import EngineConfig
from breakq.infrastructure.data import SyntheticProvider
from breakq.domain.signals import DonchianBreakout

SYMBOLS = ["ALPHA", "BETA", "GAMMA"]
VALID_REASONS = {"stop", "stop_gap", "tp1", "target", "end_of_data"}


def _run(seed: int = 11, bars: int = 2200, min_score: float = 40.0):
    provider = SyntheticProvider(seed=seed)
    data = {sym: provider.fetch_ohlcv(sym, "1h", limit=bars) for sym in SYMBOLS}
    cfg = EngineConfig()
    cfg.risk.min_score = min_score
    strategies = [DonchianBreakout()]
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


# ── Date-range tests ──────────────────────────────────────────────────────────

def _run_with_dates(start: str | None = None, end: str | None = None,
                    bars: int = 2200, seed: int = 42):
    """Helper: run a backtest with optional start_date / end_date."""
    import pandas as pd
    provider = SyntheticProvider(seed=seed)
    data = {sym: provider.fetch_ohlcv(sym, "4h", limit=bars) for sym in SYMBOLS}
    cfg = EngineConfig()
    cfg.risk.min_score = 40.0
    cfg.backtest.warmup_bars = 50
    if start:
        cfg.backtest.start_date = start
    if end:
        cfg.backtest.end_date = end
    strategies = [DonchianBreakout()]
    result = Backtester(strategies, cfg, calendar="crypto").run(data, "4h")
    return result, cfg


def test_date_range_equity_timestamps_within_bounds():
    """All equity-curve timestamps must fall within [start_date, end_date]."""
    import pandas as pd
    start = "2025-06-01"
    end   = "2025-09-30"

    # Build synthetic data anchored so the date range falls inside it
    provider = SyntheticProvider(seed=7)
    raw = {sym: provider.fetch_ohlcv(sym, "4h", limit=3000) for sym in SYMBOLS}

    # Shift the index so our date window is inside the data
    mid = pd.Timestamp("2025-08-01", tz="UTC")
    for sym in SYMBOLS:
        df = raw[sym].copy()
        shift = mid - df.index[len(df) // 2]
        df.index = df.index + shift
        raw[sym] = df

    cfg = EngineConfig()
    cfg.risk.min_score = 40.0
    cfg.backtest.warmup_bars = 50
    cfg.backtest.start_date = start
    cfg.backtest.end_date = end
    strategies = [DonchianBreakout()]
    result = Backtester(strategies, cfg, calendar="crypto").run(raw, "4h")

    if result.equity.empty:
        pytest.skip("no bars survived the date-range slice (data may not overlap)")

    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts   = pd.Timestamp(end,   tz="UTC") + pd.Timedelta(days=1)

    assert (result.equity.index >= start_ts).all(), \
        "equity has timestamps before start_date"
    assert (result.equity.index < end_ts).all(), \
        "equity has timestamps after end_date"


def test_start_date_only_no_early_bars():
    """With only start_date, no bar should precede the start boundary."""
    import pandas as pd
    provider = SyntheticProvider(seed=13)
    raw = {sym: provider.fetch_ohlcv(sym, "4h", limit=2500) for sym in SYMBOLS}

    # Anchor data around 2025
    anchor = pd.Timestamp("2025-07-01", tz="UTC")
    for sym in SYMBOLS:
        df = raw[sym].copy()
        shift = anchor - df.index[len(df) // 2]
        df.index = df.index + shift
        raw[sym] = df

    cfg = EngineConfig()
    cfg.risk.min_score = 40.0
    cfg.backtest.warmup_bars = 50
    cfg.backtest.start_date = "2025-09-01"
    strategies = [DonchianBreakout()]
    result = Backtester(strategies, cfg, calendar="crypto").run(raw, "4h")

    if result.equity.empty:
        pytest.skip("no data after start_date in synthetic window")

    start_ts = pd.Timestamp("2025-09-01", tz="UTC")
    assert (result.equity.index >= start_ts).all(), \
        "equity has timestamps before start_date"


def test_end_date_only_no_late_bars():
    """With only end_date, no bar should come after the end boundary (inclusive day)."""
    import pandas as pd
    provider = SyntheticProvider(seed=17)
    raw = {sym: provider.fetch_ohlcv(sym, "4h", limit=2500) for sym in SYMBOLS}

    anchor = pd.Timestamp("2025-07-01", tz="UTC")
    for sym in SYMBOLS:
        df = raw[sym].copy()
        shift = anchor - df.index[len(df) // 2]
        df.index = df.index + shift
        raw[sym] = df

    cfg = EngineConfig()
    cfg.risk.min_score = 40.0
    cfg.backtest.warmup_bars = 50
    cfg.backtest.end_date = "2025-06-01"
    strategies = [DonchianBreakout()]
    result = Backtester(strategies, cfg, calendar="crypto").run(raw, "4h")

    if result.equity.empty:
        pytest.skip("no data before end_date in synthetic window")

    end_ts = pd.Timestamp("2025-06-01", tz="UTC") + pd.Timedelta(days=1)
    assert (result.equity.index < end_ts).all(), \
        "equity has timestamps after end_date"



def test_strategy_risk_scale_halves_leg_size():
    """risk.strategy_risk_scale multiplies one leg's position size (and only
    that leg's); an empty dict is byte-for-byte identical to the default."""
    from breakq.application.backtest import Backtester
    from breakq.shared.config import EngineConfig
    from breakq.infrastructure.data import SyntheticProvider
    from breakq.domain.signals import DonchianBreakout

    syms = ["ALPHA", "BETA"]
    prov = SyntheticProvider(seed=11)
    data = {s: prov.fetch_ohlcv(s, "1h", limit=1500) for s in syms}

    def run(scale_map):
        cfg = EngineConfig()
        cfg.risk.min_score = 40.0
        cfg.risk.risk_per_trade = 0.02
        cfg.risk.strategy_risk_scale = dict(scale_map)
        return Backtester([DonchianBreakout()], cfg, calendar="crypto").run(data, "1h")

    base = run({})
    empty_default = run({"other_strategy": 0.5})   # non-matching key: inert
    assert (empty_default.equity.values == base.equity.values).all()

    halved = run({"breakout": 0.5})
    assert len(halved.trades) >= 1
    # first trade of the halved run risks half the qty of the base run's
    b0, h0 = base.trades[0], halved.trades[0]
    assert b0.symbol == h0.symbol and b0.entry_ts == h0.entry_ts
    assert h0.qty == pytest.approx(b0.qty * 0.5, rel=1e-6)
