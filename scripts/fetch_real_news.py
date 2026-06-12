"""Fetch real historical crypto news from archived RSS feeds.

Uses the Internet Archive's Wayback Machine to retrieve historical snapshots
of CoinDesk and CoinTelegraph RSS feeds, extracting real headlines with
accurate timestamps. Also fetches current live RSS feeds.

The output JSONL is fully compatible with BreakQ's ``FileNewsProvider``.

Usage
-----
    python scripts/fetch_real_news.py [--output data/real_news.jsonl]
                                      [--start 2025-01-01] [--end 2026-06-12]
                                      [--sample-days 3]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────

WAYBACK_CDX = "https://web.archive.org/cdx/search/cdx"
WAYBACK_BASE = "https://web.archive.org/web"

RSS_SOURCES = {
    "CoinDesk": {
        "live_url": "https://www.coindesk.com/arc/outboundfeeds/rss/",
        "archive_url": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    },
    "CoinTelegraph": {
        "live_url": "https://cointelegraph.com/rss",
        "archive_url": "https://cointelegraph.com/rss",
    },
}

# Crypto symbol keywords for auto-tagging
SYMBOL_KEYWORDS = {
    "BTC": ["bitcoin", "btc", "satoshi"],
    "ETH": ["ethereum", "eth", "ether", "vitalik"],
    "SOL": ["solana", "sol"],
    "BNB": ["bnb", "binance"],
    "XRP": ["xrp", "ripple"],
    "ADA": ["cardano", "ada"],
    "DOGE": ["dogecoin", "doge", "shiba"],
    "AVAX": ["avalanche", "avax"],
    "LINK": ["chainlink", "link"],
    "DOT": ["polkadot", "dot"],
}

# Global keywords that tag as market-wide
GLOBAL_KEYWORDS = ["crypto", "cryptocurrency", "defi", "nft",
                    "sec", "regulation", "etf", "fed", "fomc",
                    "stablecoin", "exchange", "bitcoin"]

USER_AGENT = "BreakQ/1.0 (quantitative research backtest tool)"
REQUEST_DELAY = 3.0   # seconds between Wayback requests
CDX_TIMEOUT = 30
FETCH_TIMEOUT = 30


@dataclass
class RawHeadline:
    ts: datetime
    title: str
    body: str = ""
    tags: list = field(default_factory=list)
    source: str = ""
    url: str = ""


def _clean_text(text: str) -> str:
    """Remove HTML entities, CDATA wrappers, and encoding artifacts."""
    if not text:
        return ""
    # Remove CDATA wrappers
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.DOTALL)
    # Common HTML entities
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&quot;", '"').replace("&#39;", "'").replace("&apos;", "'")
    # Windows-1252 artifacts that sometimes appear in Wayback content
    text = text.replace("\x92", "'").replace("\x93", '"').replace("\x94", '"')
    text = text.replace("\x96", "-").replace("\x97", "-")
    text = text.replace("\u2018", "'").replace("\u2019", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    # Strip HTML tags
    text = re.sub(r"<[^>]+>", " ", text)
    # Normalize whitespace
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _parse_rss_date(date_str: str) -> Optional[datetime]:
    """Parse RFC 2822 or ISO 8601 date strings from RSS feeds."""
    if not date_str:
        return None
    date_str = date_str.strip()

    # RFC 2822 formats
    rfc_formats = [
        "%a, %d %b %Y %H:%M:%S %z",
        "%a, %d %b %Y %H:%M:%S GMT",
        "%a, %d %b %Y %H:%M:%S %Z",
    ]
    for fmt in rfc_formats:
        try:
            dt = datetime.strptime(date_str, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue

    # ISO 8601
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass

    return None


def _auto_tag(title: str, existing_tags: list) -> list:
    """Auto-detect crypto symbols mentioned in the headline."""
    title_lower = title.lower()
    tags = set(t.upper() for t in existing_tags if t)

    for symbol, keywords in SYMBOL_KEYWORDS.items():
        for kw in keywords:
            # Word boundary match to avoid substring matches
            if re.search(r'\b' + re.escape(kw) + r'\b', title_lower):
                tags.add(symbol)
                break

    # Add "crypto" global tag if relevant
    for gk in GLOBAL_KEYWORDS:
        if re.search(r'\b' + re.escape(gk) + r'\b', title_lower):
            tags.add("crypto")
            break

    return sorted(tags)


def _parse_rss_items(xml_text: str, source: str) -> list[RawHeadline]:
    """Parse RSS XML and extract headline items."""
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        # Try cleaning common XML issues
        xml_text = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#)", "&amp;", xml_text)
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            log.warning("failed to parse RSS XML from %s: %s", source, exc)
            return []

    for item_el in root.findall(".//item"):
        title_el = item_el.find("title")
        if title_el is None or not title_el.text:
            continue

        title = _clean_text(title_el.text)
        if not title or len(title) < 10:
            continue

        # Parse publication date
        pubdate_el = item_el.find("pubDate")
        ts = _parse_rss_date(pubdate_el.text if pubdate_el is not None else "")
        if ts is None:
            continue

        # Extract body/description
        desc_el = item_el.find("description")
        body = _clean_text(desc_el.text) if desc_el is not None and desc_el.text else ""

        # Extract categories as tags
        cats = []
        for cat_el in item_el.findall("category"):
            if cat_el.text:
                cats.append(cat_el.text.strip())

        # Extract link
        link_el = item_el.find("link")
        url = link_el.text.strip() if link_el is not None and link_el.text else ""

        # Auto-tag with crypto symbols
        tags = _auto_tag(title, cats)

        items.append(RawHeadline(
            ts=ts, title=title, body=body[:500],
            tags=tags, source=source, url=url,
        ))

    return items


# ── Wayback Machine helpers ──────────────────────────────────────────

def _get_wayback_snapshots(url: str, start: str, end: str,
                            session: requests.Session) -> list[str]:
    """Get available Wayback Machine snapshot timestamps for a URL."""
    try:
        resp = session.get(
            WAYBACK_CDX,
            params={
                "url": url,
                "output": "json",
                "from": start,
                "to": end,
                "fl": "timestamp,statuscode",
                "filter": "statuscode:200",
                "collapse": "timestamp:8",  # one per day
                "limit": 10000,
            },
            timeout=CDX_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        if len(data) <= 1:
            return []
        return [row[0] for row in data[1:]]  # skip header row
    except Exception as exc:
        log.warning("CDX query failed for %s: %s", url, exc)
        return []


def _fetch_wayback_rss(url: str, timestamp: str,
                        session: requests.Session) -> str:
    """Fetch an archived RSS feed from the Wayback Machine."""
    wayback_url = f"{WAYBACK_BASE}/{timestamp}id_/{url}"
    try:
        resp = session.get(wayback_url, timeout=FETCH_TIMEOUT)
        resp.raise_for_status()
        return resp.text
    except Exception as exc:
        log.debug("Wayback fetch failed %s@%s: %s", url, timestamp, exc)
        return ""


# ── GDELT helper ─────────────────────────────────────────────────────

def _fetch_gdelt_articles(query: str, start_dt: str, end_dt: str,
                           session: requests.Session,
                           max_records: int = 250) -> list[RawHeadline]:
    """Fetch articles from GDELT DOC API for a date window."""
    items = []
    try:
        resp = session.get(
            "https://api.gdeltproject.org/api/v2/doc/doc",
            params={
                "query": query,
                "mode": "artlist",
                "format": "json",
                "maxrecords": max_records,
                "startdatetime": start_dt,
                "enddatetime": end_dt,
                "sourcelang": "english",
            },
            timeout=20,
        )
        if resp.status_code == 429:
            log.debug("GDELT rate limited, skipping window %s-%s", start_dt, end_dt)
            return []
        resp.raise_for_status()
        data = resp.json()
        for article in data.get("articles", []):
            seen = article.get("seendate", "")
            try:
                ts = datetime.strptime(seen, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            title = _clean_text(article.get("title", ""))
            if not title or len(title) < 10:
                continue
            tags = _auto_tag(title, [])
            items.append(RawHeadline(
                ts=ts, title=title,
                body="", tags=tags,
                source=article.get("domain", "GDELT"),
                url=article.get("url", ""),
            ))
    except Exception as exc:
        log.debug("GDELT fetch error: %s", exc)
    return items


# ── Main pipeline ────────────────────────────────────────────────────

def fetch_all_news(
    start_date: datetime,
    end_date: datetime,
    sample_days: int = 3,
    output_path: str = "data/real_news.jsonl",
) -> list[dict]:
    """Fetch real historical crypto news and save as JSONL."""

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    all_headlines: list[RawHeadline] = []
    seen_hashes: set[str] = set()

    def _dedup_add(items: list[RawHeadline]) -> int:
        added = 0
        for item in items:
            h = hashlib.md5(item.title.lower().encode()).hexdigest()
            if h not in seen_hashes:
                seen_hashes.add(h)
                all_headlines.append(item)
                added += 1
        return added

    start_str = start_date.strftime("%Y%m%d")
    end_str = end_date.strftime("%Y%m%d")

    # ── Step 1: Discover Wayback snapshots ────────────────────────
    log.info("Step 1: Discovering Wayback Machine RSS snapshots...")

    source_snapshots = {}
    for name, urls in RSS_SOURCES.items():
        log.info("  Querying CDX for %s...", name)
        timestamps = _get_wayback_snapshots(
            urls["archive_url"], start_str, end_str, session)
        log.info("  %s: found %d daily snapshots", name, len(timestamps))

        # Sample every N days to stay within reasonable request count
        if sample_days > 1:
            sampled = timestamps[::sample_days]
        else:
            sampled = timestamps
        source_snapshots[name] = sampled
        log.info("  %s: will fetch %d snapshots (sample every %d days)",
                 name, len(sampled), sample_days)
        time.sleep(REQUEST_DELAY)

    # ── Step 2: Fetch archived RSS feeds ──────────────────────────
    total_snapshots = sum(len(v) for v in source_snapshots.values())
    log.info("Step 2: Fetching %d archived RSS snapshots...", total_snapshots)

    fetched = 0
    for name, timestamps in source_snapshots.items():
        urls = RSS_SOURCES[name]
        for i, ts_str in enumerate(timestamps):
            xml_text = _fetch_wayback_rss(urls["archive_url"], ts_str, session)
            if xml_text and "<item>" in xml_text:
                items = _parse_rss_items(xml_text, name)
                added = _dedup_add(items)
                fetched += 1
                if fetched % 10 == 0 or fetched == 1:
                    log.info("  [%d/%d] %s@%s: %d items (%d new) | total unique: %d",
                             fetched, total_snapshots, name, ts_str[:8],
                             len(items), added, len(all_headlines))
            else:
                log.debug("  [%d/%d] %s@%s: empty/invalid", fetched + 1,
                          total_snapshots, name, ts_str[:8])
                fetched += 1
            time.sleep(REQUEST_DELAY)

    log.info("  Archived feeds: %d unique headlines from %d fetches",
             len(all_headlines), fetched)

    # ── Step 3: Fetch live RSS feeds ──────────────────────────────
    log.info("Step 3: Fetching live RSS feeds...")

    for name, urls in RSS_SOURCES.items():
        try:
            resp = session.get(urls["live_url"], timeout=15)
            if resp.status_code == 200 and "<item>" in resp.text:
                items = _parse_rss_items(resp.text, f"{name} (live)")
                added = _dedup_add(items)
                log.info("  %s live: %d items (%d new)", name, len(items), added)
        except Exception as exc:
            log.warning("  %s live RSS failed: %s", name, exc)
        time.sleep(1)

    # ── Step 4: Try GDELT for additional coverage ─────────────────
    log.info("Step 4: Attempting GDELT for additional coverage...")

    gdelt_queries = [
        "bitcoin OR ethereum cryptocurrency",
        "solana OR cardano OR polkadot crypto",
        "binance OR ripple OR chainlink defi",
    ]
    gdelt_count = 0
    # Try GDELT with weekly windows across the date range
    current = start_date
    window_days = 30  # month-long windows
    while current < end_date and gdelt_count < 5:
        window_end = min(current + timedelta(days=window_days), end_date)
        for query in gdelt_queries:
            items = _fetch_gdelt_articles(
                query,
                current.strftime("%Y%m%d%H%M%S"),
                window_end.strftime("%Y%m%d%H%M%S"),
                session, max_records=250,
            )
            if items:
                added = _dedup_add(items)
                log.info("  GDELT %s-%s: %d items (%d new)",
                         current.strftime("%Y-%m-%d"),
                         window_end.strftime("%Y-%m-%d"),
                         len(items), added)
                gdelt_count += 1
            else:
                log.debug("  GDELT rate-limited or empty for %s-%s",
                          current.strftime("%Y-%m-%d"),
                          window_end.strftime("%Y-%m-%d"))
                # If rate limited, stop trying GDELT
                break
            time.sleep(6)  # GDELT wants 5s between requests
        current = window_end
        if gdelt_count == 0:
            log.info("  GDELT unavailable (rate limited), skipping")
            break

    # ── Step 5: Filter and finalize ───────────────────────────────
    log.info("Step 5: Filtering and finalizing...")

    # Filter to our date range
    all_headlines = [
        h for h in all_headlines
        if start_date <= h.ts <= end_date
    ]
    # Sort chronologically
    all_headlines.sort(key=lambda h: h.ts)

    log.info("  Headlines in date range: %d", len(all_headlines))

    # Tag statistics
    from collections import Counter
    tag_counts = Counter()
    for h in all_headlines:
        for t in h.tags:
            tag_counts[t] += 1
    source_counts = Counter(h.source for h in all_headlines)

    # ── Step 6: Save as JSONL ─────────────────────────────────────
    log.info("Step 6: Saving to %s...", output_path)

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    records = []
    with open(output_path, "w", encoding="utf-8") as fh:
        for h in all_headlines:
            rec = {
                "ts": h.ts.isoformat(),
                "title": h.title,
                "body": h.body,
                "tags": h.tags,
                "source": h.source,
            }
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            records.append(rec)

    log.info("Wrote %d real headlines to %s", len(records), output_path)

    # Print summary
    print(f"\n{'=' * 60}")
    print(f"  Real News Fetch Complete")
    print(f"{'=' * 60}")
    print(f"\nTotal unique headlines: {len(records)}")
    print(f"Date range: {all_headlines[0].ts.date() if all_headlines else 'N/A'}"
          f" -> {all_headlines[-1].ts.date() if all_headlines else 'N/A'}")
    print(f"\nBy source:")
    for src, count in source_counts.most_common():
        print(f"  {src:30s} {count:5d}")
    print(f"\nBy crypto tag:")
    for tag, count in tag_counts.most_common(15):
        print(f"  {tag:10s} {count:5d}")

    return records


def main():
    parser = argparse.ArgumentParser(
        description="Fetch real historical crypto news for BreakQ backtesting")
    parser.add_argument("--output", default="data/real_news.jsonl",
                        help="Output JSONL path")
    parser.add_argument("--start", default="2025-01-01",
                        help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end", default="2026-06-13",
                        help="End date (YYYY-MM-DD)")
    parser.add_argument("--sample-days", type=int, default=3,
                        help="Sample one Wayback snapshot every N days")
    args = parser.parse_args()

    start = datetime.strptime(args.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = datetime.strptime(args.end, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    fetch_all_news(start, end, sample_days=args.sample_days,
                   output_path=args.output)


if __name__ == "__main__":
    main()
