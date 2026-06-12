import pandas as pd

class DataError(Exception):
    """Raised when data fetching fails."""
    pass

class DataProvider:
    calendar: str
    def fetch_ohlcv(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        raise NotImplementedError
