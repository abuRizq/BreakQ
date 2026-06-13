from __future__ import annotations

from typing import Optional

import pandas as pd


class DataError(Exception):
    """Raised when data fetching fails."""
    pass


class DataProvider:
    calendar: str

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        start: Optional[pd.Timestamp] = None,
        end: Optional[pd.Timestamp] = None,
    ) -> pd.DataFrame:
        """Fetch OHLCV bars.

        Args:
            symbol:    Trading pair / ticker.
            timeframe: Bar interval string (e.g. '4h', '1d').
            limit:     Maximum number of bars to return when *start* / *end*
                       are not given (last N bars).  Providers MAY fetch more
                       when date bounds are supplied and then slice.
            start:     Inclusive lower bound (UTC). If provided the provider
                       returns bars with index >= start.
            end:       Inclusive upper bound (UTC). If provided the provider
                       returns bars with index <= end.
        """
        raise NotImplementedError
