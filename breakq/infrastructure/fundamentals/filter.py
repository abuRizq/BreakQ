"""The fundamental/news filter: event blackouts, sentiment vetoes, and a
soft "news" scoring component.

``evaluate(symbol, direction, ts)`` is the single entry point used by both
the live scanner and the backtester. Every check is bounded by the signal
bar timestamp ``ts`` — live and backtest take the identical code path, the
project-wide lookahead discipline:

* **blackout** — scheduled events are known ex-ante, so a signal inside
  ``[event - pre, event + post]`` is vetoed (``news_blackout:<name>``);
* **sentiment veto** — headlines published at or before ``ts`` are scored;
  a long against strongly negative news (or a short against strongly
  positive news) is vetoed (``sentiment_conflict``);
* **soft component** — direction-aligned sentiment is mapped to [0, 1] and
  exposed as the ``news`` composite-score component (weight configurable,
  0 by default). No relevant news yields no component, never a penalty.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from breakq.shared.config import FundamentalsConfig
from breakq.domain.models import dir_sign
from .assets import aliases, base_asset
from .events import EventCalendar
from .news import (
    CryptoCompareNewsProvider,
    FileNewsProvider,
    NewsProvider,
    NullNewsProvider,
)
from .sentiment import aggregate_sentiment

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FilterDecision:
    """Outcome of one fundamental/news evaluation for a (symbol, direction)
    at a bar timestamp. Snapshot-able into the analytical ledger."""

    allowed: bool
    reason: str | None = None           # veto reason when not allowed
    sentiment: float | None = None      # aggregate sentiment in [-1, 1]
    news_count: int = 0                 # relevant headlines considered
    blackout_event: str | None = None   # name of the active blackout event
    hours_to_event: float | None = None # signed hours until that event
    component: float | None = None      # [0, 1] "news" scoring component

    def to_snapshot(self) -> dict:
        """Ledger ``features.fundamentals`` group (Phase 1, causal)."""
        return {
            "sentiment": round(self.sentiment, 4) if self.sentiment is not None else None,
            "news_count": self.news_count,
            "blackout_event": self.blackout_event,
            "hours_to_event": round(self.hours_to_event, 2)
                              if self.hours_to_event is not None else None,
            "component": round(self.component, 4) if self.component is not None else None,
        }


ALLOW = FilterDecision(allowed=True)


def _build_news_provider(cfg: FundamentalsConfig) -> NewsProvider:
    name = (cfg.news_provider or "none").lower()
    if name == "none":
        return NullNewsProvider()
    if name == "file":
        if not cfg.news_file:
            raise ValueError("fundamentals.news_provider='file' requires fundamentals.news_file")
        return FileNewsProvider(cfg.news_file)
    if name == "cryptocompare":
        return CryptoCompareNewsProvider(ttl_seconds=cfg.cache_ttl_seconds)
    raise ValueError(
        f"unknown fundamentals.news_provider {cfg.news_provider!r} "
        "(choose cryptocompare | file | none)"
    )


class FundamentalFilter:
    """Evaluates event-risk and news sentiment for trade signals."""

    def __init__(self, cfg: FundamentalsConfig,
                 news: NewsProvider | None = None,
                 calendar: EventCalendar | None = None):
        self.cfg = cfg
        if calendar is not None:
            self.calendar = calendar
        elif cfg.enabled and cfg.calendar_file:
            self.calendar = EventCalendar.from_yaml(cfg.calendar_file)
            log.info("fundamentals: loaded %d calendar events from %s",
                     len(self.calendar), cfg.calendar_file)
        else:
            self.calendar = EventCalendar([])
        if news is not None:
            self.news = news
        elif cfg.enabled:
            self.news = _build_news_provider(cfg)
        else:
            self.news = NullNewsProvider()
        self._alias_cache: dict[str, tuple[str, ...]] = {}

    @classmethod
    def disabled(cls) -> "FundamentalFilter":
        return cls(FundamentalsConfig(enabled=False),
                   news=NullNewsProvider(), calendar=EventCalendar([]))

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled

    def _aliases(self, asset: str) -> tuple[str, ...]:
        cached = self._alias_cache.get(asset)
        if cached is None:
            cached = aliases(asset)
            self._alias_cache[asset] = cached
        return cached

    def evaluate(self, symbol: str, direction: str, ts) -> FilterDecision:
        """Decide whether a signal may act, using only information available
        at bar timestamp ``ts``."""
        if not self.cfg.enabled:
            return ALLOW
        dir_sign(direction)  # validate early
        if not isinstance(ts, datetime):
            ts = ts.to_pydatetime()
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        asset = base_asset(symbol)

        event = self.calendar.active_blackout(
            symbol, asset, ts,
            pre_hours=self.cfg.blackout_pre_hours,
            post_hours=self.cfg.blackout_post_hours,
            min_impact=self.cfg.min_impact,
        )
        hours_to = (event.ts - ts).total_seconds() / 3600.0 if event else None

        items = self.news.fetch(asset, ts)
        result = aggregate_sentiment(
            items, self._aliases(asset), ts,
            lookback_hours=self.cfg.sentiment_lookback_hours,
            half_life_hours=self.cfg.sentiment_half_life_hours,
        )
        sentiment = result.score if result else None
        n_items = result.n_items if result else 0
        component = None
        if sentiment is not None:
            component = min(1.0, max(0.0, 0.5 + 0.5 * dir_sign(direction) * sentiment))

        if event is not None:
            return FilterDecision(
                allowed=False, reason=f"news_blackout:{event.name}",
                sentiment=sentiment, news_count=n_items,
                blackout_event=event.name, hours_to_event=hours_to,
                component=component,
            )

        veto = self.cfg.sentiment_veto
        if sentiment is not None and veto > 0:
            conflicting = (direction == "long" and sentiment <= -veto) or \
                          (direction == "short" and sentiment >= veto)
            if conflicting:
                return FilterDecision(
                    allowed=False, reason="sentiment_conflict",
                    sentiment=sentiment, news_count=n_items,
                    component=component,
                )

        return FilterDecision(
            allowed=True, sentiment=sentiment, news_count=n_items,
            component=component,
        )
