"""Bar clock + cycle scheduler: the live loops' candlestick/cycle arithmetic.

Covers the pure boundary math in ``shared.timeframes`` (bar-open floor, latest
closed bar, next close, the weekly Monday anchor) and the ``CycleScheduler``
cadence rules (bar-aligned signal wakes with grace and provider clock offset,
manage/rescan interleaving with deterministic precedence, the legacy fixed-poll
mode, and the jittered exponential error backoff).
"""
from datetime import datetime, timedelta, timezone

import pytest

from breakq.shared.timeframes import (
    floor_bar_open, latest_closed_bar_open, next_bar_close,
)
from breakq.application.scanning.cadence import (
    BACKOFF_BASE_S, BACKOFF_CAP_S, MANAGE, RESCAN, RESCAN_AFTER_S, SIGNAL,
    CycleScheduler,
)


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


# ── bar clock ─────────────────────────────────────────────────────────────────
def test_floor_bar_open_4h():
    assert floor_bar_open(_utc(2026, 7, 3, 13, 37), "4h") == _utc(2026, 7, 3, 12)
    # exactly on a boundary floors to itself
    assert floor_bar_open(_utc(2026, 7, 3, 12), "4h") == _utc(2026, 7, 3, 12)


def test_latest_closed_bar_open_is_one_bar_behind_the_floor():
    # at 13:37 the 12:00 bar is still forming; the newest CLOSED bar opened 08:00
    assert latest_closed_bar_open(_utc(2026, 7, 3, 13, 37), "4h") == _utc(2026, 7, 3, 8)
    # exactly at 12:00 the 08:00 bar just closed
    assert latest_closed_bar_open(_utc(2026, 7, 3, 12), "4h") == _utc(2026, 7, 3, 8)


def test_next_bar_close_is_strictly_in_the_future():
    assert next_bar_close(_utc(2026, 7, 3, 13, 37), "4h") == _utc(2026, 7, 3, 16)
    # on the boundary, that bar JUST closed — the next close is a full bar out
    assert next_bar_close(_utc(2026, 7, 3, 12), "4h") == _utc(2026, 7, 3, 16)


def test_weekly_bars_anchor_on_monday():
    # 2026-07-03 is a Friday; the weekly bar opened Monday 2026-06-29 00:00 UTC
    assert floor_bar_open(_utc(2026, 7, 3, 13, 37), "1w") == _utc(2026, 6, 29)
    assert next_bar_close(_utc(2026, 7, 3, 13, 37), "1w") == _utc(2026, 7, 6)


# ── aligned signal wakes ──────────────────────────────────────────────────────
def test_signal_wake_is_bar_close_plus_grace():
    sched = CycleScheduler("4h", grace_s=10.0)
    wake, kind = sched.next_wake(_utc(2026, 7, 3, 13, 37))
    assert (wake, kind) == (_utc(2026, 7, 3, 16, 0, 10), SIGNAL)


def test_signal_wake_shifts_with_the_provider_clock_offset():
    # A UTC+3 server (MT5/FTMO style) closes its 4h bars at UTC 01/05/09/...:
    # at UTC 02:00 the next provider bar close is UTC 05:00.
    sched = CycleScheduler("4h", grace_s=10.0, offset_fn=lambda: 3 * 3600.0)
    wake, kind = sched.next_wake(_utc(2026, 7, 3, 2, 0))
    assert (wake, kind) == (_utc(2026, 7, 3, 5, 0, 10), SIGNAL)


def test_manage_cycles_interleave_between_bar_closes():
    sched = CycleScheduler("4h", grace_s=10.0, manage_every_s=60.0)
    now = _utc(2026, 7, 3, 13, 0)
    wake, kind = sched.next_wake(now)
    assert (wake, kind) == (now + timedelta(seconds=60), MANAGE)


def test_signal_wake_wins_when_the_bar_close_is_nearer_than_a_manage_sweep():
    sched = CycleScheduler("4h", grace_s=10.0, manage_every_s=60.0)
    now = _utc(2026, 7, 3, 15, 59, 40)          # close+grace lands in 30s
    wake, kind = sched.next_wake(now)
    assert (wake, kind) == (_utc(2026, 7, 3, 16, 0, 10), SIGNAL)


def test_rescan_wake_fires_early_and_beats_a_tied_manage_sweep():
    # rescan requested, manage cadence equal to the rescan delay: the full
    # rescan (which includes management) must win the tie.
    sched = CycleScheduler("4h", grace_s=10.0, manage_every_s=RESCAN_AFTER_S)
    now = _utc(2026, 7, 3, 13, 0)
    wake, kind = sched.next_wake(now, rescan=True)
    assert (wake, kind) == (now + timedelta(seconds=RESCAN_AFTER_S), RESCAN)


def test_rescan_never_outlives_the_next_bar_close():
    # 30s before the close+grace wake: the rescan (+60s) would land after the
    # fresh bar's own scan, so the SIGNAL wake supersedes it.
    sched = CycleScheduler("4h", grace_s=10.0)
    now = _utc(2026, 7, 3, 15, 59, 40)
    wake, kind = sched.next_wake(now, rescan=True)
    assert (wake, kind) == (_utc(2026, 7, 3, 16, 0, 10), SIGNAL)


def test_legacy_mode_reproduces_fixed_polling():
    sched = CycleScheduler("4h", align=False, poll_s=300.0,
                           manage_every_s=60.0)   # manage is an aligned-only idea
    now = _utc(2026, 7, 3, 13, 37)
    wake, kind = sched.next_wake(now, rescan=True)
    assert (wake, kind) == (now + timedelta(seconds=300), SIGNAL)


def test_broken_offset_fn_never_stops_the_clock():
    def _boom():
        raise RuntimeError("offset source down")
    sched = CycleScheduler("4h", grace_s=0.0, offset_fn=_boom)
    wake, kind = sched.next_wake(_utc(2026, 7, 3, 13, 0))
    assert (wake, kind) == (_utc(2026, 7, 3, 16, 0), SIGNAL)


# ── error backoff ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("n,base", [(1, 5.0), (2, 10.0), (3, 20.0), (10, 300.0)])
def test_backoff_is_exponential_jittered_and_capped(n, base):
    expect = min(BACKOFF_CAP_S, base)
    for _ in range(50):
        got = CycleScheduler.backoff_s(n)
        assert expect * 0.8 - 1e-9 <= got <= expect * 1.2 + 1e-9
    assert BACKOFF_BASE_S == 5.0
