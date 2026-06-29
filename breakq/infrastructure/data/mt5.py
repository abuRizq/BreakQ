"""MetaTrader 5 market-data provider — the FTMO/MT5 kline feed.

Reads OHLCV bars from a running MetaTrader 5 terminal so the live scanner runs on
the *same* feed the orders execute against (FTMO's prices), instead of a crypto
exchange.  Implements the ``DataProvider`` contract used by the scanner and the
cache wrapper.

Two MT5-specific caveats are handled here:

  * **Closed bars only.**  ``copy_rates_from_pos(sym, tf, 0, n)`` includes the
    still-forming current bar at the end; we drop it (the no-lookahead invariant
    forbids acting on an unclosed bar), matching every other provider.
  * **Server time.**  MT5 bar timestamps are in the *broker server's* timezone,
    not UTC.  We localise them to UTC for a consistent index; the offset is a
    constant shift, so it does not affect the (relative) signal logic, but it is
    why this feed is for *live scanning*, not for splicing against UTC-stamped
    backtest caches.

``MetaTrader5`` is an optional, Windows-only dependency, imported lazily.
"""
from __future__ import annotations

import logging
from typing import Optional

import pandas as pd

from .base import DataError, DataProvider

log = logging.getLogger(__name__)


def _import_mt5():
    try:
        import MetaTrader5 as mt5  # type: ignore
        return mt5
    except Exception as exc:  # noqa: BLE001
        raise DataError(
            "the 'MetaTrader5' package is required for the mt5 data provider "
            "(`pip install MetaTrader5`, Windows only) and a running MT5 terminal"
        ) from exc


class MT5Provider(DataProvider):
    """OHLCV from a MetaTrader 5 terminal (FTMO's feed)."""

    market = "mt5"

    # BreakQ timeframe string -> MT5 TIMEFRAME_* attribute name.
    _TF = {
        "1m": "TIMEFRAME_M1", "5m": "TIMEFRAME_M5", "15m": "TIMEFRAME_M15",
        "30m": "TIMEFRAME_M30", "1h": "TIMEFRAME_H1", "2h": "TIMEFRAME_H2",
        "4h": "TIMEFRAME_H4", "6h": "TIMEFRAME_H6", "8h": "TIMEFRAME_H8",
        "12h": "TIMEFRAME_H12", "1d": "TIMEFRAME_D1", "1w": "TIMEFRAME_W1",
    }

    def __init__(self, mt5=None, *, initialize: bool = True):
        self.calendar = "24/5"   # FX/CFD week (closed weekends) — informational
        self._mt5 = mt5
        self._initialized = False
        if initialize and mt5 is None:
            # Defer the (optional) import + initialize until first fetch so the
            # provider can be constructed on any platform.
            self._lazy = True
        else:
            self._lazy = False
            self._ensure()

    def _ensure(self) -> None:
        if self._initialized:
            return
        if self._mt5 is None:
            self._mt5 = _import_mt5()
        if not self._mt5.initialize():
            raise DataError(f"MT5 initialize failed: {self._mt5.last_error()}")
        self._initialized = True

    def _tf(self, timeframe: str):
        name = self._TF.get(timeframe)
        if name is None:
            raise DataError(f"unsupported MT5 timeframe {timeframe!r}")
        return getattr(self._mt5, name)

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        start: Optional[pd.Timestamp] = None,
        end: Optional[pd.Timestamp] = None,
    ) -> pd.DataFrame:
        self._ensure()
        mt5 = self._mt5
        if not mt5.symbol_select(symbol, True):
            raise DataError(f"could not select MT5 symbol {symbol}")
        tf = self._tf(timeframe)

        if start is not None or end is not None:
            lo = start.to_pydatetime() if start is not None else None
            hi = (end or pd.Timestamp.utcnow()).to_pydatetime()
            rates = mt5.copy_rates_range(symbol, tf, lo, hi)
        else:
            # +1 so we can safely drop the forming bar and still return *limit*.
            rates = mt5.copy_rates_from_pos(symbol, tf, 0, int(limit) + 1)

        if rates is None or len(rates) == 0:
            raise DataError(f"no MT5 rates for {symbol} ({mt5.last_error()})")

        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df.set_index("time", inplace=True)
        # tick_volume is the reliable volume on FX/CFD (real_volume is often 0).
        df["volume"] = df.get("real_volume", 0)
        if (df["volume"] == 0).all() and "tick_volume" in df:
            df["volume"] = df["tick_volume"]
        for col in ("open", "high", "low", "close", "volume"):
            df[col] = df[col].astype(float)
        df = df[["open", "high", "low", "close", "volume"]]

        # Drop the still-forming last bar when fetching the latest window.
        if start is None and end is None and len(df) > 1:
            df = df.iloc[:-1]
        return df.tail(limit) if (start is None and end is None) else df


__all__ = ["MT5Provider"]
