"""Symbol -> base asset mapping and news-relevance aliases.

Market symbols come in exchange-specific shapes (``BTCUSDT``, ``BTC-USD``,
``BTC/USDT``, plain equity tickers). News items, on the other hand, talk
about *assets* ("Bitcoin", "BTC"). This module normalizes between the two.
"""
from __future__ import annotations

# Quote currencies stripped from the right of a pair symbol, longest first
# so e.g. "FDUSD" wins over "USD".
QUOTE_SUFFIXES = (
    "FDUSD", "USDT", "USDC", "BUSD", "TUSD",
    "USD", "EUR", "GBP", "JPY", "TRY",
    "BTC", "ETH", "BNB",
)

# Asset code -> tuple of aliases searched for in news titles/bodies/tags.
# The asset code itself is always implicitly included.
ASSET_ALIASES: dict[str, tuple[str, ...]] = {
    "BTC": ("Bitcoin",),
    "ETH": ("Ethereum", "Ether"),
    "SOL": ("Solana",),
    "BNB": ("Binance Coin", "BNB Chain"),
    "XRP": ("Ripple",),
    "ADA": ("Cardano",),
    "DOGE": ("Dogecoin",),
    "AVAX": ("Avalanche",),
    "LINK": ("Chainlink",),
    "DOT": ("Polkadot",),
    "MATIC": ("Polygon",),
    "LTC": ("Litecoin",),
    "ATOM": ("Cosmos",),
    "NEAR": ("NEAR Protocol",),
    "ARB": ("Arbitrum",),
    "OP": ("Optimism",),
}


def base_asset(symbol: str) -> str:
    """Extract the base asset code from a market symbol.

    ``BTCUSDT`` -> ``BTC``; ``BTC-USD`` / ``BTC/USDT`` -> ``BTC``;
    ``AAPL`` -> ``AAPL`` (no quote suffix: the symbol is the asset).
    """
    s = symbol.strip().upper()
    for sep in ("/", "-", "_"):
        if sep in s:
            return s.split(sep, 1)[0]
    for quote in QUOTE_SUFFIXES:
        if s.endswith(quote) and len(s) > len(quote):
            return s[: -len(quote)]
    return s


def aliases(asset: str) -> tuple[str, ...]:
    """All names a news item may use for this asset (code included)."""
    code = asset.strip().upper()
    return (code,) + ASSET_ALIASES.get(code, ())
