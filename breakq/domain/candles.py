"""Candle (OHLCV) hygiene: normalization + integrity audit for live bar feeds.

Backtests read a frozen cache, but a LIVE feed can hand the scanner anything:
out-of-order or duplicated timestamps after a reconnect, NaN/zero rows from a
half-written kline, OHLC rows that violate their own envelope (high < low),
or — worst of all — a still-forming candle leaking through as "closed", which
would break the no-lookahead invariant at the exact place it matters most.
Industry practice is to treat every fetched window as untrusted input and pass
it through one sanitizer before any indicator sees it.

``sanitize_ohlcv`` is that gate.  It is pure (pandas in, pandas out, the clock
is *passed in*), so it lives in the domain layer and is directly testable:

* sorts a non-monotonic index and drops duplicate timestamps (keep last — the
  venue's latest revision of a bar wins),
* drops corrupt rows (NaN OHLCV, non-positive prices, high/low that do not
  envelope open/close),
* drops any bar that cannot be closed yet given the provider's clock
  (``open + timeframe > provider_now + skew``) — the forming-candle guard,
* counts missing boundaries in the retained window (informational: weekend
  gaps are normal on 24/5 feeds).

Everything it did is reported in a ``CandleAudit`` so the scanner can log the
repairs and the narration layer can explain a skipped symbol with numbers.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from breakq.shared.timeframes import tf_seconds

OHLC = ("open", "high", "low", "close")
# Relative slack for the high/low envelope test so vendor rounding on the last
# decimal is never treated as corruption.
_ENVELOPE_RTOL = 1e-9


@dataclass
class CandleAudit:
    """What the sanitizer found (and fixed) in one fetched window."""
    symbol: str
    timeframe: str
    issues: list[str] = field(default_factory=list)   # human-readable repairs
    dropped_rows: int = 0                             # corrupt rows removed
    dropped_forming: int = 0                          # unclosed bars removed
    gaps: int = 0                                     # missing boundaries (info)
    fatal: str = ""                                   # non-empty => frame unusable

    @property
    def clean(self) -> bool:
        """True when the window needed no repairs at all."""
        return not self.issues and not self.fatal


def sanitize_ohlcv(df: pd.DataFrame, symbol: str, timeframe: str, *,
                   now: pd.Timestamp | None = None,
                   clock_offset_s: float = 0.0,
                   forming_skew_s: float = 2.0) -> tuple[pd.DataFrame, CandleAudit]:
    """Return (clean_frame, audit) for one fetched OHLCV window.

    *now* is the caller's wall clock (aware UTC); when given, the forming-bar
    guard drops any bar whose close time lies in the provider's future
    (``clock_offset_s`` shifts to the provider/server clock, ``forming_skew_s``
    tolerates small clock skew).  When *now* is None the guard is skipped
    (historical windows).
    """
    audit = CandleAudit(symbol=symbol, timeframe=timeframe)
    if df is None or len(df) == 0:
        audit.fatal = "empty frame"
        return df, audit
    missing = [c for c in (*OHLC, "volume") if c not in df.columns]
    if missing:
        audit.fatal = f"missing column(s): {', '.join(missing)}"
        return df, audit

    out = df
    # 1) a tz-naive index cannot be compared against the clock — localize it.
    if out.index.tz is None:
        out = out.tz_localize("UTC")
        audit.issues.append("tz-naive index localized to UTC")

    # 2) ordering + duplicates (reconnects/re-fetches splice out of order).
    if not out.index.is_monotonic_increasing:
        out = out.sort_index()
        audit.issues.append("non-monotonic index sorted")
    if out.index.has_duplicates:
        n = len(out)
        out = out[~out.index.duplicated(keep="last")]
        audit.issues.append(f"{n - len(out)} duplicate timestamp(s) dropped "
                            "(kept the venue's last revision)")

    # 3) corrupt rows: NaN OHLCV, non-positive prices, broken envelope.
    prices = out[list(OHLC)]
    bad = prices.isna().any(axis=1) | out["volume"].isna() | (prices <= 0).any(axis=1)
    tol = out["high"].abs() * _ENVELOPE_RTOL
    bad |= (out["high"] < out["low"] - tol)
    bad |= (out["high"] < out[["open", "close"]].max(axis=1) - tol)
    bad |= (out["low"] > out[["open", "close"]].min(axis=1) + tol)
    if bool(bad.any()):
        audit.dropped_rows = int(bad.sum())
        audit.issues.append(f"{audit.dropped_rows} corrupt row(s) dropped "
                            "(NaN / non-positive / high-low envelope violation)")
        out = out[~bad]

    # 4) the forming-candle guard: a bar stamped `open` is only closed once the
    #    provider's clock passes `open + timeframe`.
    if now is not None and len(out):
        provider_now = pd.Timestamp(now) + pd.Timedelta(seconds=clock_offset_s)
        closes = out.index + pd.Timedelta(seconds=tf_seconds(timeframe))
        forming = closes > provider_now + pd.Timedelta(seconds=forming_skew_s)
        if bool(forming.any()):
            audit.dropped_forming = int(forming.sum())
            audit.issues.append(
                f"{audit.dropped_forming} still-forming bar(s) dropped "
                "(close time in the provider's future — no-lookahead guard)")
            out = out[~forming]

    if len(out) == 0:
        audit.fatal = "no usable bars after sanitization"
        return out, audit

    # 5) gap count over the retained window — informational only (weekend/halt
    #    gaps are expected on 24/5 feeds; the staleness check owns dead feeds).
    step = tf_seconds(timeframe)
    span = (out.index[-1] - out.index[0]).total_seconds()
    expected = int(span // step) + 1
    if expected > len(out):
        audit.gaps = expected - len(out)
        audit.issues.append(f"{audit.gaps} missing bar boundary(ies) in the "
                            "window (weekend/halt gaps are normal on 24/5 feeds)")
    return out, audit


__all__ = ["CandleAudit", "sanitize_ohlcv", "OHLC"]
