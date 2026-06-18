import numpy as np
import pandas as pd
import pytest


def make_breakout_df(n: int = 300, lookback: int = 20, seed: int = 0) -> pd.DataFrame:
    """Gently drifting, range-bound series with one engineered volume-confirmed
    breakout on the final bar."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    close = 100.0 + np.linspace(0.0, 1.5, n) + rng.normal(0.0, 0.15, n)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + 0.10
    low = np.minimum(open_, close) - 0.10
    volume = 1000.0 * (1.0 + rng.normal(0.0, 0.05, n)).clip(0.5)

    # engineered breakout on the last bar
    close[-1] = high[:-1][-lookback:].max() + 0.8
    open_[-1] = close[-2]
    high[-1] = close[-1] + 0.10
    low[-1] = min(open_[-1], close[-1]) - 0.05
    volume[-1] = 5000.0

    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=idx,
    )


@pytest.fixture
def breakout_df():
    return make_breakout_df()


def make_meanrev_df(n: int = 300, lookback: int = 20, seed: int = 1,
                    direction: str = "down") -> pd.DataFrame:
    """A quiet, range-bound series (low ADX) with one engineered final-bar
    dislocation: a sharp dip below the lower Bollinger band (``direction='down'``,
    a mean-reversion long setup) or a spike above the upper band (``'up'``, a
    short setup).  Mirrors ``make_breakout_df`` but for the reversion regime."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    # tight, mean-reverting range around 100 -> narrow bands, low trend strength
    close = 100.0 + rng.normal(0.0, 0.15, n)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + 0.10
    low = np.minimum(open_, close) - 0.10
    volume = 1000.0 * (1.0 + rng.normal(0.0, 0.05, n)).clip(0.5)

    # engineered dislocation on the last bar (well beyond a ~0.6-wide band)
    if direction == "down":
        close[-1] = 98.0
        open_[-1] = close[-2]
        low[-1] = close[-1] - 0.10
        high[-1] = open_[-1] + 0.05
    else:
        close[-1] = 102.0
        open_[-1] = close[-2]
        high[-1] = close[-1] + 0.10
        low[-1] = open_[-1] - 0.05
    volume[-1] = 5000.0

    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=idx,
    )


@pytest.fixture
def meanrev_df():
    return make_meanrev_df()
