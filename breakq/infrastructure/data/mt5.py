"""MetaTrader 5 market-data provider — the FTMO/MT5 kline feed.

Reads OHLCV bars from a running MetaTrader 5 terminal so the live scanner runs on
the *same* feed the orders execute against (FTMO's prices), instead of a crypto
exchange.  Implements the ``DataProvider`` contract used by the scanner and the
cache wrapper.

Three MT5-specific caveats are handled here:

  * **Closed bars only.**  ``copy_rates_from_pos(sym, tf, 0, n)`` includes the
    still-forming current bar at the end; we drop it (the no-lookahead invariant
    forbids acting on an unclosed bar), matching every other provider.
  * **Server time.**  MT5 bar timestamps are in the *broker server's* timezone,
    not UTC.  We localise them to UTC for a consistent index; the offset is a
    constant shift, so it does not affect the (relative) signal logic, but it is
    why this feed is for *live scanning*, not for splicing against UTC-stamped
    backtest caches.
  * **Lazy history sync => the "fire from the first candle" fix.**  A terminal
    back-fills a symbol's bars *on demand*: the FIRST ``copy_rates_from_pos`` on a
    fresh terminal (or a symbol just added to Market Watch) often returns a short
    window while the download is still in flight.  A short window starves the
    indicator warm-up (EMA-200 needs 200 bars; the trend filter needs 210 => ~35
    days on 4h), so a naive one-shot fetch would leave the bot **cold for ~35 days**
    while enough bars accumulate live.  ``fetch_ohlcv`` therefore re-polls (nudging
    the terminal to reach deeper) until the full requested window is synced, and
    ``warmup`` pre-loads every symbol at startup — so the very first scan already
    has a complete indicator window and can act on a breakout immediately.

``MetaTrader5`` is an optional, Windows-only dependency, imported lazily.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import pandas as pd

from breakq.shared.timeframes import tf_seconds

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

    # Broker server timezones sit on half-hour multiples; an offset estimate is
    # only trusted when the raw tick-vs-local delta is this close to one (a
    # stale tick from a quiet/closed market misses the grid and is rejected).
    _OFFSET_STEP_S = 1800.0
    _OFFSET_TOL_S = 180.0
    _OFFSET_MAX_S = 26 * 3600.0

    def __init__(self, mt5=None, *, initialize: bool = True,
                 sync_attempts: int = 8, sync_backoff_s: float = 0.75):
        self.calendar = "24/5"   # FX/CFD week (closed weekends) — informational
        # Estimated broker-server clock offset vs UTC (see DataProvider port):
        # MT5 stamps bars in *server* time, so the bar clock (staleness,
        # bar-close alignment, expected-bar sync) must shift by this.  Refined
        # from the freshest tick on every fetch; 0.0 until first estimated.
        self.clock_offset_s = 0.0
        self._mt5 = mt5
        self._initialized = False
        # History-sync retry budget (see the module docstring): the terminal
        # back-fills bars lazily, so a single request can return a short window.
        # We re-poll up to *sync_attempts* times, pausing *sync_backoff_s* between
        # attempts to let the async download progress, so the full warm-up window
        # is present on the FIRST scan instead of accumulating over ~35 days live.
        self._sync_attempts = max(1, int(sync_attempts))
        self._sync_backoff_s = max(0.0, float(sync_backoff_s))
        # Defer the (optional) import + initialize until first fetch when no mt5
        # handle is injected, so the provider can be constructed on any platform.
        if not (initialize and mt5 is None):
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
        self._update_clock_offset(symbol)

        if start is not None or end is not None:
            lo = start.to_pydatetime() if start is not None else None
            hi = (end or pd.Timestamp.utcnow()).to_pydatetime()
            rates = mt5.copy_rates_range(symbol, tf, lo, hi)
        else:
            # +1 so we can safely drop the forming bar and still return *limit*.
            # Retry so the terminal's lazily-synced history is fully back-filled
            # before we return (the fire-from-first-candle warm-up guarantee).
            rates = self._history(symbol, timeframe, tf, int(limit) + 1)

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

    def _history(self, symbol: str, timeframe: str, tf, count: int):
        """Fetch up to *count* raw MT5 rate rows for the latest window, re-polling
        until the terminal has back-filled its lazily-synced history.

        MT5 downloads a symbol's bars on demand; the first request on a fresh
        terminal frequently returns a short window while the download is still in
        flight.  We re-poll (nudging the terminal to reach deeper each time) up to
        ``sync_attempts`` times, keeping the deepest window seen, so the caller
        gets the full requested depth on the FIRST scan rather than waiting for
        bars to trickle in over ~35 days of live 4h candles.  Returns the deepest
        rate array obtained (never fewer bars than a single call)."""
        mt5 = self._mt5
        best = None
        best_n = 0
        for attempt in range(self._sync_attempts):
            rates = mt5.copy_rates_from_pos(symbol, tf, 0, int(count))
            n = 0 if rates is None else len(rates)
            if n > best_n:
                best, best_n = rates, n
            if best_n >= count:
                return best
            if attempt < self._sync_attempts - 1:
                # Nudge the terminal to download deeper history, then wait for the
                # async fetch before re-polling.
                self._request_backfill(symbol, timeframe, tf, int(count))
                if self._sync_backoff_s:
                    time.sleep(self._sync_backoff_s)
        if 0 < best_n < count:
            log.warning(
                "MT5 history for %s %s stalled at %d/%d bars after %d attempt(s) — "
                "the terminal may still be downloading history (open the symbol's "
                "%s chart and scroll back to force a deeper sync)",
                symbol, timeframe, best_n, count, self._sync_attempts, timeframe)
        return best

    def _update_clock_offset(self, symbol: str) -> None:
        """Best-effort re-estimate of the broker server clock's offset vs UTC.

        MT5 stamps bars (and ticks) in the *server's* wall clock rendered as
        epoch seconds, so ``last_tick.time - local_utc_now`` approximates the
        server offset, biased slightly low by the age of the last tick.  The
        estimate is only adopted when it lands near a half-hour multiple (real
        server timezones do) within a small tolerance — a stale tick from a
        quiet or closed market misses that grid and is ignored, keeping the
        previous estimate.  Requires a reasonably NTP-synced local clock."""
        tick_fn = getattr(self._mt5, "symbol_info_tick", None)
        if not callable(tick_fn):
            return
        try:
            tick = tick_fn(symbol)
        except Exception:  # noqa: BLE001 - offset estimation must never break a fetch
            return
        t = float(getattr(tick, "time", 0) or 0) if tick is not None else 0.0
        if t <= 0:
            return
        raw = t - time.time()
        rounded = round(raw / self._OFFSET_STEP_S) * self._OFFSET_STEP_S
        if abs(rounded) <= self._OFFSET_MAX_S and abs(raw - rounded) <= self._OFFSET_TOL_S:
            if rounded != self.clock_offset_s:
                log.info("MT5 server clock offset estimated at %+.0f min vs UTC",
                         rounded / 60.0)
            self.clock_offset_s = rounded

    def _request_backfill(self, symbol: str, timeframe: str, tf, count: int) -> None:
        """Best-effort nudge that asks the terminal to download deeper history for
        *symbol*.  Requesting a dated range that reaches further back than the
        cache triggers MT5's on-demand sync; any failure is ignored (we simply
        re-poll ``copy_rates_from_pos``, which itself keeps the download going)."""
        cr_from = getattr(self._mt5, "copy_rates_from", None)
        if not callable(cr_from):
            return
        try:
            span = pd.Timedelta(seconds=tf_seconds(timeframe) * (count + 5))
            date_from = (pd.Timestamp.utcnow() - span).to_pydatetime()
            cr_from(symbol, tf, date_from, int(count))
        except Exception:  # noqa: BLE001 - a sync nudge only; the retry loop covers it
            pass

    def warmup(self, symbols, timeframe: str, bars: int) -> dict[str, int]:
        """Proactively pre-load each symbol's history so the first live scan already
        has a full indicator warm-up window (EMA-200 etc.).  This is the
        operator-visible "ready from the first candle" guarantee — it forces the
        terminal to sync history at startup instead of the bot warming up over ~35
        days of live 4h bars.  Returns ``{symbol: bars_available}``; best-effort (a
        symbol that errors is logged and reported as 0)."""
        self._ensure()
        out: dict[str, int] = {}
        for sym in symbols:
            try:
                df = self.fetch_ohlcv(sym, timeframe, limit=int(bars))
                out[sym] = len(df)
            except DataError as exc:
                log.warning("warmup: could not preload %s: %s", sym, exc)
                out[sym] = 0
        return out


__all__ = ["MT5Provider"]
