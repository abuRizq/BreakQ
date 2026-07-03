"""Cycle cadence for the live loops (scan / paper / live) — the bar clock.

Signals in this engine exist only on CLOSED bars, so the industry-standard
cadence is event-driven, not fixed-interval polling:

* **Signal cycles** run once per bar, aligned to the bar-close boundary plus a
  small *grace* delay (the venue needs a moment to finalize the candle and the
  feed to publish it).  A fixed 300 s poll on a 4h frame both detects a new bar
  ~150 s late on average AND re-scans the same closed bar ~47 times for nothing;
  alignment fixes both at once.
* **Manage cycles** (live trading only) interleave between bar closes at a much
  faster cadence: risk truth — venue-side fills, naked positions, the kill
  switch, the FTMO loss lines on real account equity — changes tick by tick,
  not bar by bar, so it must be watched far more often than signals are.
* **Rescan wakes** re-run a signal cycle shortly after one that left *laggards*
  (symbols whose expected closed bar had not been published yet), so a slow
  feed heals within the bar instead of waiting for the next one.
* **Error backoff**: a failed cycle retries on an exponential, jittered delay
  instead of hammering a struggling feed/venue at full poll cadence.

The scheduler is pure arithmetic over aware UTC datetimes (all the IO stays in
the loops), so every cadence rule is unit-testable.  Bar boundaries live on the
*provider's* clock: an MT5 broker server runs its own timezone, so its bars
close at UTC boundaries shifted by the provider's ``clock_offset_s`` — the
scheduler asks ``offset_fn`` each time because the offset is (re)estimated live.
"""
from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from breakq.shared.timeframes import next_bar_close

# One retry ladder for every loop: 5 s, 10 s, 20 s, ... capped at 5 min, with
# +/-20% jitter so restarting fleets do not thundering-herd a venue.
BACKOFF_BASE_S = 5.0
BACKOFF_CAP_S = 300.0
# How soon after a signal cycle with laggards the loop retries a full scan.
RESCAN_AFTER_S = 60.0
# Give up re-scanning for a bar's laggards after this many attempts (a truly
# dead symbol is the staleness check's job, not the rescan loop's).
MAX_RESCANS_PER_BAR = 8

SIGNAL = "signal"   # full cycle: scan -> signals -> entries (+ management)
MANAGE = "manage"   # management-only cycle: no scan, no entries
RESCAN = "rescan"   # early full cycle re-run because the last scan left laggards


class CycleScheduler:
    """Decides when the next cycle runs and of which kind.

    ``align=True`` (the default) gives the bar-aligned cadence above;
    ``align=False`` reproduces the legacy fixed ``poll_s`` loop exactly (every
    wake is a full signal cycle), kept as the operator escape hatch.
    """

    def __init__(self, timeframe: str, *, align: bool = True,
                 grace_s: float = 10.0, manage_every_s: float = 0.0,
                 poll_s: float = 300.0,
                 offset_fn: Callable[[], float] | None = None):
        self.timeframe = timeframe
        self.align = bool(align)
        self.grace_s = max(0.0, float(grace_s))
        self.manage_every_s = max(0.0, float(manage_every_s))
        self.poll_s = max(1.0, float(poll_s))
        self._offset_fn = offset_fn or (lambda: 0.0)

    # ── boundary math ─────────────────────────────────────────────────────────
    def _offset(self) -> timedelta:
        try:
            off = float(self._offset_fn() or 0.0)
        except Exception:  # noqa: BLE001 - a broken offset must not stop the clock
            off = 0.0
        return timedelta(seconds=off)

    def next_signal_time(self, now: datetime) -> datetime:
        """UTC wall-clock instant of the next signal cycle: the moment the
        provider's clock crosses a bar boundary, plus the grace delay.  A
        provider running UTC+off closes its bars *off* earlier on the UTC
        clock, hence the shift out and back."""
        off = self._offset()
        return next_bar_close(now + off, self.timeframe) - off \
            + timedelta(seconds=self.grace_s)

    def next_wake(self, now: datetime, *, rescan: bool = False) -> tuple[datetime, str]:
        """(when, kind) of the next cycle.  *rescan* asks for an early full
        re-scan because the last scan left laggard symbols behind."""
        if not self.align:
            return now + timedelta(seconds=self.poll_s), SIGNAL
        wake, kind = self.next_signal_time(now), SIGNAL
        if rescan:
            retry = now + timedelta(seconds=RESCAN_AFTER_S)
            if retry < wake:
                wake, kind = retry, RESCAN
        if self.manage_every_s > 0:
            manage = now + timedelta(seconds=self.manage_every_s)
            if manage < wake:
                wake, kind = manage, MANAGE
        return wake, kind

    # ── error backoff ─────────────────────────────────────────────────────────
    @staticmethod
    def backoff_s(consecutive_errors: int) -> float:
        """Jittered exponential retry delay after the n-th consecutive failed
        cycle (n >= 1): base·2^(n-1) capped, ±20% jitter."""
        n = max(1, int(consecutive_errors))
        base = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2.0 ** (n - 1)))
        return base * random.uniform(0.8, 1.2)


def sleep_until(when: datetime) -> None:
    """Sleep until *when* (aware UTC), at least 1 s — the floor keeps a
    mis-computed past wake from turning the loop hot, and self-corrects after
    a machine suspend/resume because every wake is recomputed from *now*."""
    delay = (when - datetime.now(timezone.utc)).total_seconds()
    time.sleep(max(1.0, delay))


__all__ = ["CycleScheduler", "SIGNAL", "MANAGE", "RESCAN", "sleep_until",
           "BACKOFF_BASE_S", "BACKOFF_CAP_S",
           "RESCAN_AFTER_S", "MAX_RESCANS_PER_BAR"]
