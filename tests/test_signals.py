import numpy as np
import pandas as pd

from breakq.shared.config import RiskConfig
from breakq.domain.signals import (
    CompressionExpansion, DonchianBreakout, SessionORB, SnapBack,
    TimeSeriesMomentum, build_signal, enrich,
)
from breakq.domain.signals.scoring import composite, grade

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
        CompressionExpansion({"min_squeeze_bars": 1, "arm_grace_bars": 5}),
        CompressionExpansion({"min_squeeze_bars": 1, "arm_grace_bars": 5,
                              "vol_z_min": 0.5, "max_ratio": 0.95,
                              "use_trend_filter": True}),
        TimeSeriesMomentum({"velocity_min": 0.1, "adx_min": 0,
                            "use_trend_filter": False}),
        TimeSeriesMomentum({"velocity_min": 0.1, "adx_min": 0,
                            "use_trend_filter": False, "er_min": 0.3}),
        SnapBack({"stretch_atr_min": 0.0, "rsi_hi": 50.0, "rsi_lo": 50.0,
                  "adx_max": 99.0}),
        SnapBack({"stretch_atr_min": 0.0, "rsi_hi": 50.0, "rsi_lo": 50.0,
                  "adx_max": 99.0, "natr_rank_max": 0.6}),
        SnapBack({"stretch_atr_min": 0.0, "rsi_hi": 50.0, "rsi_lo": 50.0,
                  "adx_max": 99.0, "trigger": "reject"}),
        SessionORB({"session": "week", "vol_z_min": -5.0}),
        SessionORB({"session": "day", "vol_z_min": -5.0}),
        SessionORB({"session": "week", "vol_z_min": -5.0, "min_range_atr": 0.5,
                    "max_range_atr": 6.0, "use_trend_filter": True}),
    ):
        l1, s1, _ = strat.compute(enrich(breakout_df))
        l2, s2, _ = strat.compute(enrich(df2))
        assert l1.iloc[:cut].equals(l2.iloc[:cut]), f"{strat.name} long leaks future data"
        assert s1.iloc[:cut].equals(s2.iloc[:cut]), f"{strat.name} short leaks future data"








def test_build_signal_levels_and_score(breakout_df):
    fdf = enrich(breakout_df)
    strat = _strategy_for_test()
    long_mask, _, sdf = strat.compute(fdf)
    i = len(sdf) - 1
    assert bool(long_mask.iloc[i])
    comps = strat.components(sdf, i, "long")
    assert set(comps) == {"trend", "velocity", "volume", "quality", "structure"}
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
    full = composite({"trend": 1.0, "velocity": 1.0, "volume": 1.0,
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
