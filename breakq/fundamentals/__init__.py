"""Fundamental & news filter package.

Combines a scheduled-event calendar (macro prints, token unlocks, network
upgrades) with lexicon-based news sentiment to veto signals trading into
event risk or against strongly conflicting headlines, and to contribute an
optional ``news`` component to the composite score.
"""
from .assets import aliases, base_asset
from .events import CalendarEvent, EventCalendar
from .filter import ALLOW, FilterDecision, FundamentalFilter
from .news import (
    CryptoCompareNewsProvider,
    FileNewsProvider,
    NewsItem,
    NewsProvider,
    NullNewsProvider,
)
from .sentiment import SentimentResult, aggregate_sentiment, score_text

__all__ = [
    # filter
    "ALLOW",
    "FilterDecision",
    "FundamentalFilter",
    # events
    "CalendarEvent",
    "EventCalendar",
    # news
    "CryptoCompareNewsProvider",
    "FileNewsProvider",
    "NewsItem",
    "NewsProvider",
    "NullNewsProvider",
    # sentiment
    "SentimentResult",
    "aggregate_sentiment",
    "score_text",
    # assets
    "aliases",
    "base_asset",
]
