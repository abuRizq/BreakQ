import numpy as np
import pandas as pd

from breakq.config import RiskConfig
from breakq.signals import DonchianBreakout, MomentumPullback, SqueezeBreakout, build_signal, enrich
from breakq.signals.scoring import composite, grade

from conftest import make_breakout_df


def _strategy_for_test():
    # neutralize the chop-hostile filters so the engineered bar is isolated
    return DonchianBreakout({"adx_min": 0, "vol_z_min": 2.0})


def test_breakout_fires_only_on_engineered_bar(breakout_df):
    fdf = enrich(breakout_df)
    long_mask, short_mask, _ = _strategy_for_test().compute(fdf)
    assert bool(long_mask.iloc[-1])
    assert int(long_mask.iloc[:-1].sum()) == 0  # volume gate blocks everything else
    assert int(short_mask.sum()) == 0


def test_no_lookahead_for_all_strategies(breakout_df):
    """Mutating future bars must not change any signal in the past."""
    cut = len(breakout_df) - 30
    df2 = breakout_df.copy()
    rng = np.random.default_rng(42)
    for col in ("open", "high", "low", "close", "volume"):
        df2.iloc[cut:, df2.columns.get_loc(col)] *= 1.0 + rng.uniform(0.05, 0.3, len(df2) - cut)

    for strat in (
        DonchianBreakout({"adx_min": 0, "vol_z_min": 0.0}),
        SqueezeBreakout({"min_squeeze_bars": 1}),
        MomentumPullback({"adx_min": 0}),
    ):
        l1, s1, _ = strat.compute(enrich(breakout_df))
        l2, s2, _ = strat.compute(enrich(df2))
        assert l1.iloc[:cut].equals(l2.iloc[:cut]), f"{strat.name} long leaks future data"
        assert s1.iloc[:cut].equals(s2.iloc[:cut]), f"{strat.name} short leaks future data"


def _squeeze_cycle_df(n=900, seed=3):
    """Volatility cycles: calm consolidation patches punctuated by bursts, so the
    squeeze repeatedly compresses then releases (>5 fires). The releases vary in
    thrust and choppiness, so the quality gates actually have something to cut."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2023-01-01", periods=n, freq="4h", tz="UTC")
    t = np.arange(n)
    vol = 0.004 + 0.02 * (np.sin(t / 40.0) > 0.6).astype(float)  # periodic bursts
    rets = rng.normal(0.0006, 1.0, n) * vol
    close = 100.0 * np.cumprod(1.0 + rets)
    open_ = np.roll(close, 1); open_[0] = close[0]
    high = np.maximum(open_, close) * (1.0 + 0.5 * vol)
    low = np.minimum(open_, close) * (1.0 - 0.5 * vol)
    volume = 1000.0 * (1.0 + rng.normal(0.0, 0.05, n)).clip(0.5)
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "volume": volume}, index=idx)


def test_squeeze_quality_gates_inert_and_subset():
    """The squeeze quality gates (thrust floor + choppiness band) must (a) be inert
    at their default values and (b) only ever REMOVE fires -- the gated fire set is
    a strict subset of the raw set. This is the structural guarantee behind the
    squeeze fix: the gates tighten entry quality, they never invent new signals."""
    fdf = enrich(_squeeze_cycle_df())
    raw_l, raw_s, _ = SqueezeBreakout({"min_squeeze_bars": 1}).compute(fdf.copy())
    raw = raw_l | raw_s
    assert raw.sum() > 5  # the fixture genuinely produces squeeze releases

    # explicit default gate values reproduce the raw set exactly (inert defaults)
    inert_l, inert_s, _ = SqueezeBreakout(
        {"min_squeeze_bars": 1, "mom_atr_min": 0.0, "ci_min": 0.0, "ci_max": 200.0}
    ).compute(fdf.copy())
    assert (inert_l | inert_s).equals(raw)

    # tightened gates: a strict subset (nothing added, strictly fewer)
    gated_l, gated_s, _ = SqueezeBreakout(
        {"min_squeeze_bars": 1, "mom_atr_min": 0.4, "ci_min": 40.0, "ci_max": 50.0}
    ).compute(fdf.copy())
    gated = gated_l | gated_s
    assert (gated & ~raw).sum() == 0
    assert gated.sum() < raw.sum()


def test_squeeze_quality_gates_no_lookahead():
    """The gates read causal release-bar features (momentum, choppiness); mutating
    future bars must not change any past fire."""
    df = _squeeze_cycle_df()
    cut = len(df) - 30
    df2 = df.copy()
    rng = np.random.default_rng(11)
    for col in ("open", "high", "low", "close", "volume"):
        df2.iloc[cut:, df2.columns.get_loc(col)] *= 1.0 + rng.uniform(0.05, 0.3, len(df2) - cut)
    strat = SqueezeBreakout({"min_squeeze_bars": 1, "mom_atr_min": 0.4,
                             "ci_min": 40.0, "ci_max": 50.0})
    l1, s1, _ = strat.compute(enrich(df))
    l2, s2, _ = strat.compute(enrich(df2))
    assert l1.iloc[:cut].equals(l2.iloc[:cut])
    assert s1.iloc[:cut].equals(s2.iloc[:cut])


def test_build_signal_levels_and_score(breakout_df):
    fdf = enrich(breakout_df)
    strat = _strategy_for_test()
    long_mask, _, sdf = strat.compute(fdf)
    i = len(sdf) - 1
    assert bool(long_mask.iloc[i])
    comps = strat.components(sdf, i, "long")
    assert set(comps) == {"trend", "momentum", "volume", "quality", "structure"}
    assert all(0.0 <= v <= 1.0 for v in comps.values())

    risk = RiskConfig(stop_atr_mult=2.0, target_r_multiples=(1.0, 2.0, 3.0))
    sig = build_signal("TEST", "1h", strat.name, "long", sdf, i, comps, risk)
    atr_v = float(sdf["atr"].iloc[i])
    assert sig.entry == float(sdf["close"].iloc[i])
    assert abs(sig.stop - (sig.entry - 2.0 * atr_v)) < 1e-9
    assert abs(sig.targets[0] - (sig.entry + 2.0 * atr_v)) < 1e-9  # 1R above
    assert abs(sig.targets[2] - (sig.entry + 6.0 * atr_v)) < 1e-9  # 3R above
    assert 0.0 <= sig.score <= 100.0
    assert sig.grade in "ABCD"


def test_composite_renormalizes_missing_components():
    full = composite({"trend": 1.0, "momentum": 1.0, "volume": 1.0,
                      "quality": 1.0, "structure": 1.0, "rs": 1.0})
    partial = composite({"trend": 1.0})
    assert abs(full - 100.0) < 1e-9
    assert abs(partial - 100.0) < 1e-9
    half = composite({"trend": 0.5})
    assert abs(half - 50.0) < 1e-9
    assert grade(80) == "A" and grade(65) == "B" and grade(55) == "C" and grade(10) == "D"


def test_unknown_strategy_param_rejected():
    import pytest

    with pytest.raises(ValueError):
        DonchianBreakout({"lookbock": 20})  # typo must fail loudly
