"""Scheduled economic / asset event calendar and blackout-window logic.

Calendars hold *scheduled* events (FOMC decisions, CPI prints, token
unlocks, network upgrades) whose timestamps are published ahead of time —
so blocking entries *before* an event is causal, not lookahead: a live
trader on that bar would have known the event was coming.

Events load from a YAML file::

    events:
      - ts: 2026-06-17T18:00:00Z
        name: FOMC rate decision
        impact: high            # low | medium | high
        scope: global           # or comma-separated symbols/assets: "BTCUSDT,ETH"
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import yaml

IMPACT_ORDER = {"low": 0, "medium": 1, "high": 2}


def _parse_ts(value) -> datetime:
    """Normalize YAML timestamps (datetime, date or ISO string) to aware UTC."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    s = str(value).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class CalendarEvent:
    ts: datetime
    name: str
    impact: str = "high"        # low | medium | high
    scope: str = "global"       # "global" or comma-separated symbols/assets
    source: str = ""

    def __post_init__(self):
        if self.impact not in IMPACT_ORDER:
            raise ValueError(
                f"event {self.name!r}: invalid impact {self.impact!r} "
                f"(choose {' | '.join(IMPACT_ORDER)})"
            )

    def applies_to(self, symbol: str, asset: str) -> bool:
        if self.scope.strip().lower() == "global":
            return True
        wanted = {symbol.upper(), asset.upper()}
        return any(tok.strip().upper() in wanted for tok in self.scope.split(","))


@dataclass
class EventCalendar:
    """Chronologically sorted set of scheduled events."""

    events: list = field(default_factory=list)

    def __post_init__(self):
        self.events = sorted(self.events, key=lambda e: e.ts)
        self._keys = [e.ts for e in self.events]

    def __len__(self) -> int:
        return len(self.events)

    @classmethod
    def from_yaml(cls, path: str) -> "EventCalendar":
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        if data is None:
            raw = []
        elif isinstance(data, dict):
            raw = data.get("events") or []
        elif isinstance(data, list):
            raw = data
        else:
            raw = data  # falls through to the type check below
        if not isinstance(raw, list):
            raise ValueError(f"calendar file {path} must contain an 'events' list")
        events = []
        for entry in raw:
            if not isinstance(entry, dict) or "ts" not in entry or "name" not in entry:
                raise ValueError(f"calendar file {path}: every event needs 'ts' and 'name'")
            events.append(CalendarEvent(
                ts=_parse_ts(entry["ts"]),
                name=str(entry["name"]),
                impact=str(entry.get("impact", "high")).lower(),
                scope=str(entry.get("scope", "global")),
                source=str(entry.get("source", "")),
            ))
        return cls(events)

    def active_blackout(
        self,
        symbol: str,
        asset: str,
        ts: datetime,
        pre_hours: float,
        post_hours: float,
        min_impact: str = "high",
    ) -> CalendarEvent | None:
        """The first applicable event whose blackout window contains ``ts``.

        A blackout spans ``[event.ts - pre_hours, event.ts + post_hours]``.
        """
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        threshold = IMPACT_ORDER.get(min_impact.lower(), IMPACT_ORDER["high"])
        # Candidate events fall in [ts - post, ts + pre]; bisect narrows the scan.
        lo = bisect.bisect_left(self._keys, ts - timedelta(hours=post_hours))
        hi = bisect.bisect_right(self._keys, ts + timedelta(hours=pre_hours))
        for event in self.events[lo:hi]:
            if IMPACT_ORDER[event.impact] < threshold:
                continue
            if event.applies_to(symbol, asset):
                return event
        return None

    def next_event(self, symbol: str, asset: str, ts: datetime,
                   min_impact: str = "low") -> CalendarEvent | None:
        """The next applicable event at or after ``ts`` (for reporting)."""
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        threshold = IMPACT_ORDER.get(min_impact.lower(), 0)
        start = bisect.bisect_left(self._keys, ts)
        for event in self.events[start:]:
            if IMPACT_ORDER[event.impact] >= threshold and event.applies_to(symbol, asset):
                return event
        return None
