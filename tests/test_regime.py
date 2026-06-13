import numpy as np
import pandas as pd
import pytest

from breakq.signals import MomentumPullback, enrich
from breakq.signals.regime import RegimeClassifier

from conftest import make_breakout_df


def _trending_df(n=400, seed=1):
    """A clean, low-noise uptrend (momentum-favourable regime)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    close = 100.0 * (1.0 + 0.004) ** np.arange(n) + rng.normal(0.0, 0.05, n)
    open_ = np.roll(close, 1); open_[0] = close[0]
    high = np.maximum(open_, close) + 0.05
    low = np.minimum(open_, close) - 0.05
    volume = 1000.0 * (1.0 + rng.normal(0.0, 0.05, n)).clip(0.5)
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "volume": volume}, index=idx)


def test_defaults_are_inert():
    """With no params the classifier admits every (non-NaN) bar."""
    fdf = enrich(_trending_df())
    mask = RegimeClassifier().trend_regime(fdf)
    # everything past the warmup is admitted (default thresholds are no-ops)
    assert mask.iloc[250:].all()


def test_score_higher_in_trend_than_chop():
    """The continuous trendiness score must rank a clean trend above chop."""
    rc = RegimeClassifier()
    trend = enrich(_trending_df())
    chop = enrich(make_breakout_df(n=400))  # range-bound by construction
    assert rc.score(trend).iloc[250:].mean() > rc.score(chop).iloc[250:].mean()


def test_tight_gate_is_restrictive():
    """A configured gate admits strictly fewer bars than the inert default."""
    fdf = enrich(_trending_df())
    inert = RegimeClassifier().trend_regime(fdf).iloc[250:].sum()
    tight = RegimeClassifier({"er_min": 0.25, "ci_max": 42.0, "adx_max": 30.0}).trend_regime(fdf).iloc[250:].sum()
    assert tight < inert


def _mixed_efficiency_df(n=600, seed=0):
    """A drift+noise series whose rolling efficiency ratio spans ~0.1-0.7, so the
    0.25 / 0.40 / 0.50 floors actually differ (a clean trend has er~=1, chop ~0)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    rets = rng.normal(0.0008, 0.02, n)
    close = 100.0 * np.cumprod(1.0 + rets)
    open_ = np.roll(close, 1); open_[0] = close[0]
    high = np.maximum(open_, close) * 1.002
    low = np.minimum(open_, close) * 0.998
    volume = 1000.0 * (1.0 + rng.normal(0.0, 0.05, n)).clip(0.5)
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "volume": volume}, index=idx)


def test_efficiency_floor_is_monotone():
    """Structural invariant behind the momentum efficiency-floor fix: raising
    er_min can only REMOVE admitted bars (the high floor is a subset of the low
    floor). This is why a higher floor strictly tightens entry quality -- the
    selection that fixed momentum's modern-regime whipsaw (er 0.25 -> 0.50)."""
    fdf = enrich(_mixed_efficiency_df())
    # gate on the efficiency floor only (ci/adx caps left inert) to isolate it
    masks = {er: RegimeClassifier({"er_min": er}).trend_regime(fdf).iloc[60:]
             for er in (0.25, 0.40, 0.50)}
    # each higher floor is a strict subset of the lower floor
    assert (masks[0.50] & ~masks[0.40]).sum() == 0  # nothing admitted only at 0.50
    assert (masks[0.40] & ~masks[0.25]).sum() == 0
    # and it is actually more selective, not vacuously equal
    assert 0 < masks[0.50].sum() < masks[0.25].sum()


def test_score_in_unit_interval():
    fdf = enrich(_trending_df())
    s = RegimeClassifier().score(fdf)
    assert ((s >= 0.0) & (s <= 1.0)).all()


def test_unknown_param_rejected():
    with pytest.raises(ValueError):
        RegimeClassifier({"er_mn": 0.2})  # typo must fail loudly


def test_regime_gated_momentum_no_lookahead():
    """The regime gate must not introduce future leakage into momentum."""
    df = _trending_df()
    cut = len(df) - 30
    df2 = df.copy()
    rng = np.random.default_rng(7)
    for col in ("open", "high", "low", "close", "volume"):
        df2.iloc[cut:, df2.columns.get_loc(col)] *= 1.0 + rng.uniform(0.05, 0.3, len(df2) - cut)
    strat = MomentumPullback({"adx_min": 0, "regime_gate": True,
                              "regime_er_min": 0.25, "regime_ci_max": 42.0})
    l1, s1, _ = strat.compute(enrich(df))
    l2, s2, _ = strat.compute(enrich(df2))
    assert l1.iloc[:cut].equals(l2.iloc[:cut])
    assert s1.iloc[:cut].equals(s2.iloc[:cut])
