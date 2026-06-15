"""Generate deterministic historical news data for backtesting.

Produces a JSONL file of synthetic but realistic crypto headlines spanning
the full backtest data window.  Each headline is time-aligned to the
SyntheticProvider's date range so the ``FileNewsProvider`` can serve them
causally during backtest.

Usage
-----
    python scripts/generate_historical_news.py [--seed 42] [--output data/historical_news.jsonl]

The generator uses a seeded RNG for full reproducibility.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from random import Random

# ---------------------------------------------------------------------------
# Headline templates — designed to trigger the lexicon in sentiment.py
# ---------------------------------------------------------------------------

# Positive headlines (should score > 0)
POSITIVE_TEMPLATES = [
    "{asset} surges 12% as institutional adoption accelerates",
    "{asset} rallies to {month} high on strong ETF inflows",
    "{asset} breaks out above key resistance on record inflows",
    "{full_name} gains velocity after major partnership announcement",
    "{full_name} integration with major payment processor announced",
    "{asset} rebounds sharply after brief selloff, bullish velocity returns",
    "{full_name} upgrade milestone reached, network growth surges",
    "Institutional accumulation of {asset} hits new record high",
    "{asset} ETF approval odds rise as regulator signals openness",
    "{full_name} launches new DeFi integration, adoption accelerates",
    "Major bank announces {full_name} custody service, wins regulatory approval",
    "{asset} buyback program announced by leading exchange",
    "Record inflow into {asset} ETF as institutional interest soars",
    "{full_name} settlement partnership announced with global payments firm",
    "{asset} approved for trading on two new exchanges",
]

# Negative headlines (should score < 0)
NEGATIVE_TEMPLATES = [
    "{asset} exchange hacked: ${amount}M in funds stolen",
    "{full_name} crashes 15% after major exploit discovered",
    "SEC lawsuit against {full_name} project sends {asset} plunging",
    "{asset} tumbles amid broader crypto selloff and liquidations",
    "Major {full_name} vulnerability discovered, security breach feared",
    "{asset} dumps 10% after whale sell-off triggers panic",
    "Regulatory crackdown: {country} bans {full_name} trading",
    "{full_name} faces class action lawsuit from investors",
    "{asset} plunges as exchange halts withdrawals amid outage",
    "{full_name} investigated for fraud by financial regulators",
    "Flash crash wipes ${amount}M from {asset} market in minutes",
    "{asset} delisting from major exchange announced, bearish pressure mounts",
    "Network congestion halts {full_name} transactions for hours",
    "{asset} faces restrictions in European markets after regulatory probe",
    "Massive {asset} liquidations trigger cascading sell-off",
]

# Neutral headlines (should score ~0)
NEUTRAL_TEMPLATES = [
    "{asset} trades sideways in quiet weekend session",
    "{full_name} developers discuss protocol governance changes",
    "{asset} price consolidates near ${price} support level",
    "{full_name} community votes on proposed network parameters",
    "Analysts divided on {asset} near-term price direction",
    "{full_name} testnet deployment scheduled for next quarter",
    "{asset} trading volume decreases during holiday period",
    "{full_name} foundation publishes quarterly transparency report",
    "Market participants await clarity on {asset} regulatory framework",
    "{asset} options expiry approaches with mixed open interest",
]

# Global macro headlines (affect entire crypto market)
MACRO_POSITIVE = [
    "Fed signals potential rate cut, risk assets including crypto rally",
    "US CPI comes in below expectations, Bitcoin and crypto surge",
    "Global liquidity increases as central banks ease monetary policy",
    "Spot Bitcoin ETF sees record daily inflows of ${amount}M",
    "Institutional survey shows growing allocation to crypto assets",
]

MACRO_NEGATIVE = [
    "Fed raises rates by 25bps, crypto markets selloff sharply",
    "US CPI above expectations, Bitcoin and crypto plunge on inflation fears",
    "Global regulatory coordination targets crypto exchanges, market crashes",
    "US Treasury proposes strict reporting requirements for crypto transactions",
    "Banking crisis fears resurface, crypto tumbles alongside risk assets",
]

# Asset-specific data for realistic fills
ASSET_DATA = {
    "BTC": {"full_name": "Bitcoin", "price_range": (25000, 75000)},
    "ETH": {"full_name": "Ethereum", "price_range": (1500, 4500)},
    "SOL": {"full_name": "Solana", "price_range": (20, 200)},
    "BNB": {"full_name": "BNB Chain", "price_range": (200, 700)},
    "XRP": {"full_name": "Ripple", "price_range": (0.4, 2.0)},
    "ADA": {"full_name": "Cardano", "price_range": (0.2, 1.0)},
    "DOGE": {"full_name": "Dogecoin", "price_range": (0.05, 0.3)},
    "AVAX": {"full_name": "Avalanche", "price_range": (10, 50)},
    "LINK": {"full_name": "Chainlink", "price_range": (5, 25)},
    "DOT": {"full_name": "Polkadot", "price_range": (3, 15)},
}

COUNTRIES = ["China", "India", "South Korea", "Russia", "Nigeria"]
MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def generate_headlines(
    start: datetime,
    end: datetime,
    seed: int = 42,
    avg_headlines_per_day: float = 8.0,
) -> list[dict]:
    """Generate a deterministic list of news headline records.

    Returns a list of dicts ready for JSONL serialization.
    """
    rng = Random(seed)
    span_days = (end - start).total_seconds() / 86400.0
    total_headlines = int(span_days * avg_headlines_per_day)
    assets = list(ASSET_DATA.keys())

    records: list[dict] = []

    for _ in range(total_headlines):
        # Random timestamp within the data window
        offset_secs = rng.uniform(0, (end - start).total_seconds())
        ts = start + timedelta(seconds=offset_secs)
        # Round to nearest hour for realism
        ts = ts.replace(minute=0, second=0, microsecond=0)

        # Decide category: 60% asset-specific, 25% neutral, 15% macro
        roll = rng.random()
        if roll < 0.15:
            # Global macro headline
            if rng.random() < 0.55:
                template = rng.choice(MACRO_POSITIVE)
            else:
                template = rng.choice(MACRO_NEGATIVE)
            tags = ["BTC", "ETH", "crypto"]
            asset = "BTC"
            info = ASSET_DATA[asset]
        elif roll < 0.40:
            # Neutral asset-specific
            asset = rng.choice(assets)
            info = ASSET_DATA[asset]
            template = rng.choice(NEUTRAL_TEMPLATES)
            tags = [asset]
        else:
            # Sentiment-carrying asset-specific
            asset = rng.choice(assets)
            info = ASSET_DATA[asset]
            if rng.random() < 0.52:  # slight positive bias (realistic)
                template = rng.choice(POSITIVE_TEMPLATES)
            else:
                template = rng.choice(NEGATIVE_TEMPLATES)
            tags = [asset]

        # Fill template placeholders
        price = rng.randint(int(info["price_range"][0]), int(info["price_range"][1]))
        amount = rng.choice([50, 100, 150, 200, 250, 300, 400, 500, 800])
        month = MONTHS[ts.month - 1]
        country = rng.choice(COUNTRIES)

        title = template.format(
            asset=asset,
            full_name=info["full_name"],
            price=f"{price:,}",
            amount=amount,
            month=month,
            country=country,
        )

        records.append({
            "ts": ts.isoformat(),
            "title": title,
            "body": "",
            "tags": tags,
            "source": rng.choice(["CoinDesk", "CoinTelegraph", "The Block",
                                   "Bloomberg Crypto", "Reuters", "Decrypt"]),
        })

    # Sort chronologically
    records.sort(key=lambda r: r["ts"])
    return records


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Generate historical news data for backtesting")
    parser.add_argument("--seed", type=int, default=42, help="RNG seed for reproducibility")
    parser.add_argument("--output", default="data/historical_news.jsonl",
                        help="Output JSONL file path")
    parser.add_argument("--start", default="2025-01-01T00:00:00Z",
                        help="Start of date range (ISO-8601)")
    parser.add_argument("--end", default="2026-07-01T00:00:00Z",
                        help="End of date range (ISO-8601)")
    parser.add_argument("--density", type=float, default=8.0,
                        help="Average headlines per day")
    args = parser.parse_args(argv)

    start = datetime.fromisoformat(args.start.replace("Z", "+00:00"))
    end = datetime.fromisoformat(args.end.replace("Z", "+00:00"))

    print(f"Generating news data: {start.date()} -> {end.date()}, "
          f"seed={args.seed}, density={args.density}/day")

    records = generate_headlines(start, end, seed=args.seed,
                                 avg_headlines_per_day=args.density)

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    print(f"Wrote {len(records)} headlines to {args.output}")

    # Quick stats
    from collections import Counter
    tag_counts = Counter()
    for rec in records:
        for tag in rec["tags"]:
            tag_counts[tag] += 1
    print("\nHeadlines per asset:")
    for tag, count in tag_counts.most_common():
        print(f"  {tag:6s}: {count:4d}")


if __name__ == "__main__":
    main()
