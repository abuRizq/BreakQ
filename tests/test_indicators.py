import numpy as np
import pandas as pd

from breakq.domain.indicators import (
    atr, choppiness_index, donchian, efficiency_ratio, ema, linreg_endpoint,
    percentile_rank, rsi, streak_true, zscore,
)


def test_ema_constant_series_is_constant():
    s = pd.Series([5.0] * 50)
    out = ema(s, 10)
    assert np.allclose(out, 5.0)
    assert out.iloc[0] == 5.0  # adjust=False seeds with the first value


def test_rsi_bounds_and_direction():
    up = pd.Series(np.linspace(100, 200, 100))
    dn = pd.Series(np.linspace(200, 100, 100))
    r_up = rsi(up, 14)
    r_dn = rsi(dn, 14)
    assert r_up.iloc[-1] > 90
    assert r_dn.iloc[-1] < 10
    mixed = pd.Series(100 + np.sin(np.arange(200) / 3.0) * 5)
    r = rsi(mixed, 14).dropna()
    assert ((r >= 0) & (r <= 100)).all()


def test_atr_converges_to_constant_range():
    n = 300
    high = pd.Series([101.0] * n)
    low = pd.Series([99.0] * n)
    close = pd.Series([100.0] * n)
    a = atr(high, low, close, 14)
    assert abs(a.iloc[-1] - 2.0) < 1e-6


def test_donchian_uses_min_periods():
    high = pd.Series(np.arange(50, dtype=float))
    low = high - 1.0
    dc = donchian(high, low, 20)
    assert dc["upper"].isna().sum() == 19
    assert dc["upper"].iloc[-1] == 49.0
    assert dc["lower"].iloc[-1] == 29.0


def test_linreg_endpoint_matches_polyfit():
    rng = np.random.default_rng(3)
    y = pd.Series(rng.normal(0, 1, 120).cumsum())
    n = 20
    out = linreg_endpoint(y, n)
    for i in (n - 1, 50, 119):
        window = y.iloc[i - n + 1: i + 1].to_numpy()
        coef = np.polyfit(np.arange(n), window, 1)
        expected = coef[0] * (n - 1) + coef[1]
        assert abs(out.iloc[i] - expected) < 1e-9


def test_percentile_rank():
    s = pd.Series(np.arange(100, dtype=float))
    pr = percentile_rank(s, 10)
    assert pr.iloc[-1] == 1.0  # strictly increasing -> current is the max
    assert np.isnan(pr.iloc[8])


def test_streak_true():
    s = pd.Series([False, True, True, True, False, True, False])
    out = streak_true(s)
    assert out.tolist() == [0, 1, 2, 3, 0, 1, 0]


def test_zscore_flags_volume_spike():
    v = pd.Series([1000.0] * 99 + [5000.0])
    z = zscore(v + pd.Series(np.random.default_rng(1).normal(0, 10, 100)), 50)
    assert z.iloc[-1] > 3


def test_efficiency_ratio_trend_vs_chop():
    # a perfectly straight ramp is maximally efficient (~1.0)
    ramp = pd.Series(np.linspace(100.0, 200.0, 100))
    er_trend = efficiency_ratio(ramp, 20)
    assert er_trend.iloc[-1] > 0.99
    # a pure zig-zag travels far but goes nowhere -> efficiency ~0
    zig = pd.Series([100.0 + (i % 2) for i in range(100)])
    er_chop = efficiency_ratio(zig, 20)
    assert er_chop.iloc[-1] < 0.1
    assert er_trend.iloc[:19].isna().all()  # needs n bars of history


def test_choppiness_index_trend_low_range_high():
    n = 120
    # a strong, low-noise uptrend should read as LOW choppiness
    close = pd.Series(np.linspace(100.0, 300.0, n))
    high, low = close + 0.5, close - 0.5
    ci_trend = choppiness_index(high, low, close, 14)
    assert ci_trend.iloc[-1] < 40.0
    # a tight oscillating range should read as HIGH choppiness
    rclose = pd.Series(100.0 + np.sin(np.arange(n)) * 2.0)
    rhigh, rlow = rclose + 0.5, rclose - 0.5
    ci_range = choppiness_index(rhigh, rlow, rclose, 14)
    assert ci_range.iloc[-1] > 60.0
