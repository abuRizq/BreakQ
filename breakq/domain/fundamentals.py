"""Domain null-object for the FundamentalGate port.

The concrete gate (event-blackout calendar + news sentiment) is an external-data
adapter and lives in ``breakq.infrastructure.fundamentals``. Application
use-cases depend only on the ``FundamentalGate`` Protocol (``breakq.domain.ports``)
and default to this no-op gate when none is injected — it always allows and is
behaviourally identical to ``FundamentalFilter.disabled()`` for the engine path
(``enabled`` is False, so callers never request a snapshot).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class _AllowDecision:
    """An always-allow decision compatible with the gate's FilterDecision."""

    allowed: bool = True
    reason: str | None = None
    sentiment: float | None = None
    news_count: int = 0
    blackout_event: str | None = None
    hours_to_event: float | None = None
    component: float | None = None

    def to_snapshot(self) -> dict:
        return {
            "sentiment": None,
            "news_count": 0,
            "blackout_event": None,
            "hours_to_event": None,
            "component": None,
        }


_ALLOW = _AllowDecision()


class NullFundamentalGate:
    """No-op gate: every signal is allowed, no news component, no blackout."""

    enabled = False
    calendar = None

    def evaluate(self, symbol: str, direction: str, ts) -> _AllowDecision:  # noqa: ARG002
        return _ALLOW
