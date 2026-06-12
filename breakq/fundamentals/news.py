"""News item model and pluggable news providers.

Three implementations, mirroring the market-data provider pattern:

* ``CryptoCompareNewsProvider`` — live headlines from the public
  CryptoCompare news API (no key required), TTL-cached per asset;
* ``FileNewsProvider`` — timestamped headlines from a local JSONL file,
  the deterministic source for backtests and tests;
* ``NullNewsProvider`` — always empty (filter degrades to calendar-only).

Provider failures are *fail-open*: a broken news API returns no items,
which yields neutral sentiment, never a veto. Blocking all entries on an
HTTP hiccup would be worse than trading without headlines.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class NewsItem:
    ts: datetime            # publication time, aware UTC
    title: str
    body: str = ""
    tags: tuple = ()
    source: str = ""


def _aware_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class NewsProvider:
    """Returns headlines known at ``now`` that may concern ``asset``.

    Implementations may over-return (extra assets, items slightly out of
    window); relevance and the causal time bound are enforced downstream
    by ``aggregate_sentiment``. They must never return items the caller
    could not have seen at ``now`` when that is knowable (file provider).
    """

    def fetch(self, asset: str, now: datetime) -> list[NewsItem]:
        raise NotImplementedError


class NullNewsProvider(NewsProvider):
    def fetch(self, asset: str, now: datetime) -> list[NewsItem]:  # noqa: ARG002
        return []


class FileNewsProvider(NewsProvider):
    """JSONL file of timestamped headlines, one object per line::

        {"ts": "2026-06-01T08:00:00Z", "title": "...", "body": "...",
         "tags": ["BTC"], "source": "example"}

    Loaded once, sorted by timestamp; ``fetch`` returns only items with
    ``ts <= now`` so backtests stay causal even before aggregation.
    """

    def __init__(self, path: str):
        self.path = path
        self.items: list[NewsItem] = []
        with open(path, "r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    ts = datetime.fromisoformat(str(rec["ts"]).replace("Z", "+00:00"))
                    self.items.append(NewsItem(
                        ts=_aware_utc(ts),
                        title=str(rec.get("title", "")),
                        body=str(rec.get("body", "")),
                        tags=tuple(rec.get("tags", ()) or ()),
                        source=str(rec.get("source", "")),
                    ))
                except (json.JSONDecodeError, KeyError, ValueError) as exc:
                    log.warning("news file %s line %d skipped: %s", path, lineno, exc)
        self.items.sort(key=lambda it: it.ts)

    def fetch(self, asset: str, now: datetime) -> list[NewsItem]:  # noqa: ARG002
        now = _aware_utc(now)
        return [it for it in self.items if it.ts <= now]


class CryptoCompareNewsProvider(NewsProvider):
    """Live crypto headlines from the public CryptoCompare news API.

    No API key required. Responses are cached per asset for ``ttl_seconds``
    so a scan cycle issues at most one request per asset.
    """

    URL = "https://min-api.cryptocompare.com/data/v2/news/"

    def __init__(self, ttl_seconds: int = 300, timeout: float = 10.0,
                 session: requests.Session | None = None):
        self.ttl = max(0, ttl_seconds)
        self.timeout = timeout
        self.session = session or requests.Session()
        self._cache: dict[str, tuple[float, list[NewsItem]]] = {}

    def fetch(self, asset: str, now: datetime) -> list[NewsItem]:  # noqa: ARG002
        asset = asset.upper()
        cached = self._cache.get(asset)
        if cached is not None and time.monotonic() - cached[0] < self.ttl:
            return cached[1]
        items: list[NewsItem] = []
        try:
            resp = self.session.get(
                self.URL, params={"lang": "EN", "categories": asset},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            for rec in resp.json().get("Data", []) or []:
                tags = [t for t in str(rec.get("tags", "")).split("|") if t]
                tags += [c for c in str(rec.get("categories", "")).split("|") if c]
                items.append(NewsItem(
                    ts=datetime.fromtimestamp(int(rec.get("published_on", 0)),
                                              tz=timezone.utc),
                    title=str(rec.get("title", "")),
                    body=str(rec.get("body", "")),
                    tags=tuple(tags),
                    source=str(rec.get("source", "")),
                ))
        except Exception as exc:  # noqa: BLE001 - fail-open: no news = neutral
            log.warning("news fetch failed for %s (fail-open, neutral): %s", asset, exc)
            return []
        self._cache[asset] = (time.monotonic(), items)
        return items
