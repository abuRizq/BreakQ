"""Vectorized technical indicators in pure numpy/pandas.

All functions are strictly causal: the value at bar i uses information from
bars <= i only. This property is what makes the backtester free of
lookahead bias, and it is covered by tests.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view


def ema(series: pd.Series, n: int) -> pd.Series:
    """Exponential moving average (span parameterization)."""
    return series.ewm(span=n, adjust=False).mean()


def sma(series: pd.Series, n: int) -> pd.Series:
    return series.rolling(n, min_periods=n).mean()


def wilder_smooth(series: pd.Series, n: int) -> pd.Series:
    """Wilder's smoothing (RMA): EMA with alpha = 1/n."""
    return series.ewm(alpha=1.0 / n, adjust=False).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    """Wilder RSI. Equivalent identity: RSI = 100 * avg_gain / (avg_gain + avg_loss)."""
    delta = close.diff()
    gain = wilder_smooth(delta.clip(lower=0.0), n)
    loss = wilder_smooth((-delta).clip(lower=0.0), n)
    denom = gain + loss
    out = 100.0 * gain / denom.where(denom > 0)
    # flat market (no gains, no losses) -> neutral 50
    return out.where(denom.isna() | (denom > 0), 50.0).clip(0.0, 100.0)


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    pc = close.shift(1)
    return pd.concat([high - low, (high - pc).abs(), (low - pc).abs()], axis=1).max(axis=1)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> pd.Series:
    return wilder_smooth(true_range(high, low, close), n)


def adx_di(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> pd.DataFrame:
    """Wilder's directional movement system. Returns plus_di, minus_di, adx."""
    up = high.diff()
    dn = -low.diff()
    plus_dm = up.where((up > dn) & (up > 0), 0.0)
    minus_dm = dn.where((dn > up) & (dn > 0), 0.0)
    atr_ = wilder_smooth(true_range(high, low, close), n)
    plus_di = 100.0 * wilder_smooth(plus_dm, n) / atr_.where(atr_ > 0)
    minus_di = 100.0 * wilder_smooth(minus_dm, n) / atr_.where(atr_ > 0)
    di_sum = plus_di + minus_di
    dx = 100.0 * (plus_di - minus_di).abs() / di_sum.where(di_sum > 0)
    adx = wilder_smooth(dx.fillna(0.0), n)
    return pd.DataFrame({"plus_di": plus_di, "minus_di": minus_di, "adx": adx})


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0) -> pd.DataFrame:
    mid = sma(close, n)
    sd = close.rolling(n, min_periods=n).std(ddof=0)
    return pd.DataFrame({"mid": mid, "upper": mid + k * sd, "lower": mid - k * sd})


def keltner(high: pd.Series, low: pd.Series, close: pd.Series,
            n: int = 20, mult: float = 1.5, atr_n: int | None = None) -> pd.DataFrame:
    typical = (high + low + close) / 3.0
    basis = ema(typical, n)
    rng = atr(high, low, close, atr_n or n)
    return pd.DataFrame({"basis": basis, "upper": basis + mult * rng, "lower": basis - mult * rng})


def donchian(high: pd.Series, low: pd.Series, n: int = 20) -> pd.DataFrame:
    """Raw (unshifted) Donchian channel. Callers must shift(1) before
    comparing the current close against it, to exclude the current bar."""
    upper = high.rolling(n, min_periods=n).max()
    lower = low.rolling(n, min_periods=n).min()
    return pd.DataFrame({"upper": upper, "lower": lower, "mid": (upper + lower) / 2.0})


def roc(close: pd.Series, n: int) -> pd.Series:
    return close.pct_change(n)


def zscore(series: pd.Series, n: int = 50) -> pd.Series:
    m = series.rolling(n, min_periods=n).mean()
    s = series.rolling(n, min_periods=n).std(ddof=0)
    return (series - m) / s.where(s > 0)


def linreg_endpoint(series: pd.Series, n: int) -> pd.Series:
    """Value of the least-squares line fitted over the trailing n bars,
    evaluated at the last bar of the window (TradingView `linreg`)."""
    y = series.to_numpy(dtype=float)
    out = np.full(len(y), np.nan)
    if len(y) >= n and n >= 2:
        win = sliding_window_view(y, n)
        x = np.arange(n, dtype=float)
        xm = x.mean()
        ym = win.mean(axis=1)
        var = ((x - xm) ** 2).mean()
        cov = ((win - ym[:, None]) * (x - xm)).mean(axis=1)
        slope = cov / var
        out[n - 1:] = ym + slope * ((n - 1) - xm)
    return pd.Series(out, index=series.index)


def percentile_rank(series: pd.Series, n: int = 100) -> pd.Series:
    """Fraction of the trailing n values that are <= the current value."""
    y = series.to_numpy(dtype=float)
    out = np.full(len(y), np.nan)
    if len(y) >= n:
        win = sliding_window_view(y, n)
        last = win[:, -1][:, None]
        out[n - 1:] = (win <= last).mean(axis=1)
    return pd.Series(out, index=series.index)


def efficiency_ratio(close: pd.Series, n: int = 20) -> pd.Series:
    """Kaufman Efficiency Ratio over the trailing n bars: net directional move
    divided by the total path length. 1.0 = a perfectly straight (trending)
    move, ~0 = pure chop. Strictly causal (uses closes up to bar i)."""
    change = (close - close.shift(n)).abs()
    path = close.diff().abs().rolling(n, min_periods=n).sum()
    return change / path.where(path > 0)


def choppiness_index(high: pd.Series, low: pd.Series, close: pd.Series,
                     n: int = 14) -> pd.Series:
    """Choppiness Index over n bars in [0, 100]: high (~>=61.8) = sideways /
    consolidating, low (~<=38.2) = a directional trend. Causal."""
    tr_sum = true_range(high, low, close).rolling(n, min_periods=n).sum()
    rng = high.rolling(n, min_periods=n).max() - low.rolling(n, min_periods=n).min()
    ratio = tr_sum / rng.where(rng > 0)
    return 100.0 * np.log10(ratio.where(ratio > 0)) / np.log10(n)


def streak_true(flag: pd.Series) -> pd.Series:
    """Length of the current consecutive run of True values (0 where False)."""
    f = flag
    if f.dtype != bool:
        f = f.fillna(False).astype(bool)
    grp = (f != f.shift()).cumsum()
    counter = f.groupby(grp).cumcount() + 1
    return counter.where(f, 0).astype(int)
