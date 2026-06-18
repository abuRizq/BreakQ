import numpy as np
import pytest

from breakq.shared.config import RiskConfig
from breakq.domain.signals import MeanReversion, build_signal, enrich

from conftest import make_meanrev_df


def _neutralized(**overrides):
    """Disable the regime / RSI / trend gates so the engineered band-pierce is
    isolated (the analogue of breakout's _strategy_for_test)."""
    params = {
        "bb_k": 4.0,            # wide band: only the engineered dislocation pierces it
        "rsi_oversold": 100.0,  # RSI gate always satisfied
        "rsi_overbought": 0.0,
        "adx_max": 1e9,         # regime gate off
        "use_trend_filter": False,
    }
    params.update(overrides)
    return MeanReversion(params)


def test_mean_reversion_fires_on_oversold_dip(meanrev_df):
    fdf = enrich(meanrev_df)
    long_mask, short_mask, _ = _neutralized().compute(fdf)
    assert bool(long_mask.iloc[-1])              # the engineered dip fires a long
    assert int(long_mask.iloc[:-1].sum()) == 0   # quiet range never pierces the wide band
    assert int(short_mask.sum()) == 0


def test_mean_reversion_fires_short_on_overbought_spike():
    fdf = enrich(make_meanrev_df(direction="up"))
    long_mask, short_mask, _ = _neutralized().compute(fdf)
    assert bool(short_mask.iloc[-1])
    assert int(short_mask.iloc[:-1].sum()) == 0
    assert int(long_mask.sum()) == 0


def test_rsi_gate_blocks_when_not_oversold(meanrev_df):
    """An impossible RSI threshold must veto the setup even past the band."""
    fdf = enrich(meanrev_df)
    long_mask, _, _ = _neutralized(rsi_oversold=0.0).compute(fdf)
    assert int(long_mask.sum()) == 0


def test_regime_gate_blocks_in_trend(meanrev_df):
    """An unreachable adx_max floor proves the non-trending regime gate is wired."""
    fdf = enrich(meanrev_df)
    long_mask, _, _ = _neutralized(adx_max=-1.0).compute(fdf)
    assert int(long_mask.sum()) == 0


def test_trend_filter_blocks_counter_trend_dip(meanrev_df):
    """With the trend filter on, a dip far below the EMA-200 is a structural
    breakdown, not a buyable pullback -> the long must be vetoed."""
    fdf = enrich(meanrev_df)
    long_mask, _, _ = _neutralized(use_trend_filter=True).compute(fdf)
    assert int(long_mask.sum()) == 0


def test_components_vocabulary_and_levels(meanrev_df):
    fdf = enrich(meanrev_df)
    strat = _neutralized()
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
    # mean-reversion long: stop below entry, targets above (R multiples of risk)
    assert abs(sig.stop - (sig.entry - 2.0 * atr_v)) < 1e-9
    assert abs(sig.targets[0] - (sig.entry + 2.0 * atr_v)) < 1e-9
    assert 0.0 <= sig.score <= 100.0
    assert sig.grade in "ABCD"


def test_components_safe_when_atr_zero(meanrev_df):
    """A degenerate zero-ATR bar returns a fully-zero, finite component dict."""
    fdf = enrich(meanrev_df)
    _, _, sdf = _neutralized().compute(fdf)
    sdf = sdf.copy()
    sdf.iloc[-1, sdf.columns.get_loc("atr")] = 0.0
    comps = _neutralized().components(sdf, len(sdf) - 1, "long")
    assert comps == {"trend": 0.0, "velocity": 0.0, "volume": 0.0, "quality": 0.0, "structure": 0.0}


def test_no_lookahead(meanrev_df):
    """Mutating future bars must not change any past mean-reversion signal."""
    df = meanrev_df
    cut = len(df) - 30
    df2 = df.copy()
    rng = np.random.default_rng(7)
    for col in ("open", "high", "low", "close", "volume"):
        df2.iloc[cut:, df2.columns.get_loc(col)] *= 1.0 + rng.uniform(0.05, 0.3, len(df2) - cut)

    strat = MeanReversion({"adx_max": 1e9, "rsi_oversold": 100.0, "use_trend_filter": False})
    l1, s1, _ = strat.compute(enrich(df))
    l2, s2, _ = strat.compute(enrich(df2))
    assert l1.iloc[:cut].equals(l2.iloc[:cut])
    assert s1.iloc[:cut].equals(s2.iloc[:cut])


def test_unknown_param_rejected():
    with pytest.raises(ValueError):
        MeanReversion({"rsi_oversld": 30})  # typo must fail loudly
