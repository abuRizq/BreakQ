"""Deterministic lexicon-based sentiment scoring for financial news.

Design constraints mirror the rest of the engine: no heavyweight ML
dependencies, fully reproducible (same input -> same score), and causal —
``aggregate_sentiment`` only consumes items with ``ts <= now``.

Per-headline score: weighted term/phrase hits with a simple negation window,
normalized and clipped to [-1, 1]. Per-asset aggregate: recency-weighted
(exponential half-life decay) mean over relevant headlines.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# Multi-word phrases are matched (and consumed) before single terms so their
# constituent words are never double counted.
PHRASES: dict[str, float] = {
    "all time high": 2.0,
    "all-time high": 2.0,
    "record high": 2.0,
    "record inflows": 2.0,
    "etf approval": 2.5,
    "etf inflows": 1.5,
    "rate cut": 1.5,
    "short squeeze": 1.5,
    "all time low": -2.0,
    "all-time low": -2.0,
    "record low": -2.0,
    "record outflows": -2.0,
    "etf rejection": -2.5,
    "etf outflows": -1.5,
    "rate hike": -1.5,
    "sell off": -2.0,
    "sell-off": -2.0,
    "rug pull": -3.0,
    "exit scam": -3.0,
    "security breach": -3.0,
    "class action": -2.0,
    "flash crash": -2.5,
    "51% attack": -3.0,
}

TERMS: dict[str, float] = {
    # positive
    "surge": 2.0, "surges": 2.0, "surged": 2.0,
    "soar": 2.0, "soars": 2.0, "soared": 2.0,
    "rally": 1.5, "rallies": 1.5, "rallied": 1.5,
    "bullish": 1.5, "breakout": 1.0, "rebound": 1.0, "rebounds": 1.0,
    "adoption": 1.5, "approval": 1.5, "approve": 1.5, "approves": 1.5, "approved": 1.5,
    "partnership": 1.5, "upgrade": 1.5, "integration": 1.0,
    "launch": 1.0, "launches": 1.0, "launched": 1.0,
    "gain": 1.0, "gains": 1.0, "gained": 1.0,
    "inflow": 1.0, "inflows": 1.0, "accumulation": 1.0, "accumulate": 1.0,
    "milestone": 1.0, "wins": 1.0, "growth": 1.0, "buyback": 1.0,
    "institutional": 0.5, "settlement": 0.5,
    # negative
    "hack": -3.0, "hacked": -3.0, "hacker": -3.0, "hackers": -3.0,
    "exploit": -3.0, "exploited": -3.0, "breach": -2.5, "breached": -2.5,
    "stolen": -2.5, "theft": -2.5, "vulnerability": -2.0,
    "lawsuit": -2.0, "sues": -2.0, "sued": -2.0, "subpoena": -2.0,
    "probe": -1.5, "investigation": -1.5, "investigates": -1.5,
    "fraud": -2.5, "scam": -2.5, "ponzi": -2.5,
    "ban": -2.0, "bans": -2.0, "banned": -2.0, "crackdown": -2.0,
    "restriction": -1.5, "restrictions": -1.5,
    "bearish": -1.5, "plunge": -2.0, "plunges": -2.0, "plunged": -2.0,
    "crash": -2.5, "crashes": -2.5, "crashed": -2.5,
    "dump": -1.5, "dumps": -1.5, "dumped": -1.5,
    "tumble": -1.5, "tumbles": -1.5, "tumbled": -1.5,
    "slump": -1.5, "slumps": -1.5, "slumped": -1.5,
    "liquidation": -1.5, "liquidations": -1.5,
    "outflow": -1.0, "outflows": -1.0,
    "bankruptcy": -3.0, "bankrupt": -3.0, "insolvency": -3.0, "insolvent": -3.0,
    "default": -2.0, "defaults": -2.0,
    "depeg": -2.5, "depegs": -2.5, "depegged": -2.5,
    "delist": -2.0, "delisting": -2.0, "delisted": -2.0,
    "halt": -1.5, "halted": -1.5, "halts": -1.5,
    "outage": -1.5, "downtime": -1.5, "congestion": -1.0,
    "selloff": -2.0, "panic": -1.5, "fear": -1.0, "fud": -1.0,
    "warning": -1.0, "warns": -1.0, "fined": -1.5, "penalty": -1.5,
    "seize": -2.0, "seized": -2.0, "arrest": -2.0, "arrested": -2.0,
}

# A negator flips and dampens sentiment terms within the next few tokens:
# "denies hack rumors" should not read as a hack.
NEGATORS = frozenset({
    "not", "no", "never", "without", "denies", "denied", "deny",
    "dismisses", "dismissed", "rejects", "rejected", "fake", "false",
    "unfounded", "debunked", "averted", "avoids", "avoided",
})

_NEGATION_WINDOW = 3   # tokens after a negator that get flipped
_NEGATION_DAMP = 0.5   # flipped terms also lose half their weight
_NORMALIZER = 3.0      # raw lexicon sum mapped to [-1, 1] via /3 then clip

_TOKEN_RE = re.compile(r"[a-z][a-z'\-]*|\d+%")


@dataclass(frozen=True)
class SentimentResult:
    """Aggregate sentiment over the relevant headlines of one asset."""

    score: float    # recency-weighted mean headline score, in [-1, 1]
    n_items: int    # number of relevant headlines that contributed


def score_text(text: str) -> float:
    """Score a single headline/body in [-1, 1]. Deterministic."""
    t = text.lower()
    raw = 0.0
    for phrase, weight in PHRASES.items():
        hits = t.count(phrase)
        if hits:
            raw += weight * hits
            t = t.replace(phrase, " ")
    negate = 0
    for token in _TOKEN_RE.findall(t):
        weight = TERMS.get(token)
        if weight is not None:
            raw += -_NEGATION_DAMP * weight if negate > 0 else weight
        if token in NEGATORS:
            negate = _NEGATION_WINDOW + 1
        if negate > 0:
            negate -= 1
    return max(-1.0, min(1.0, raw / _NORMALIZER))


def _relevance_pattern(aliases: tuple[str, ...]) -> re.Pattern:
    alts = "|".join(re.escape(a.lower()) for a in aliases if a)
    return re.compile(rf"(?<![a-z0-9])(?:{alts})(?![a-z0-9])")


def is_relevant(item, aliases: tuple[str, ...],
                pattern: re.Pattern | None = None) -> bool:
    """True if the news item mentions the asset by any alias (word-boundary
    match in title/body) or carries it as a tag."""
    pat = pattern or _relevance_pattern(aliases)
    alias_set = {a.lower() for a in aliases}
    if any(str(tag).lower() in alias_set for tag in item.tags):
        return True
    return bool(pat.search(f"{item.title} {item.body}".lower()))


def aggregate_sentiment(
    items: list,
    aliases: tuple[str, ...],
    now: datetime,
    lookback_hours: float = 24.0,
    half_life_hours: float = 6.0,
) -> SentimentResult | None:
    """Recency-weighted sentiment over the items relevant to one asset.

    Only items with ``now - lookback <= ts <= now`` contribute — items
    after ``now`` are *ignored*, which is what makes backtests causal.
    Returns None when no relevant item exists (no news != bad news).
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = now - timedelta(hours=lookback_hours)
    pattern = _relevance_pattern(aliases)

    num = den = 0.0
    n = 0
    for item in items:
        ts = item.ts if item.ts.tzinfo else item.ts.replace(tzinfo=timezone.utc)
        if ts > now or ts < cutoff:
            continue
        if not is_relevant(item, aliases, pattern):
            continue
        age_h = (now - ts).total_seconds() / 3600.0
        weight = 0.5 ** (age_h / half_life_hours) if half_life_hours > 0 else 1.0
        num += weight * score_text(f"{item.title}. {item.body}")
        den += weight
        n += 1
    if n == 0 or den <= 0:
        return None
    score = max(-1.0, min(1.0, num / den))
    if not math.isfinite(score):
        return None
    return SentimentResult(score=score, n_items=n)
