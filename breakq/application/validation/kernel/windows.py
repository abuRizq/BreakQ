"""Purged + embargoed window construction for the temporal and overfit suites.

All geometry is wall-clock (UTC timestamps), so a "6-month OOS window" means
the same span across every symbol.  The leakage controls:

- **purge**: a gap of ``purge_bars`` bar-durations between a train window's end
  and its OOS window's start — sized by the caller as (strategy warmup + the
  baseline's observed max holding period), so neither indicator state nor an
  open trade can straddle the seam.
- **embargo**: an additional guard band of ``embargo_frac`` x the OOS length
  trimmed at BOTH edges of each independent block (CPCV), damping shared
  boundary effects between adjacent blocks.

The kernel evaluates every window cold-with-context (warm indicators from
pre-window history — what live trading sees), so purge widths only need to
cover *label* overlap (open trades), not indicator warmup.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

_DAYS_PER_MONTH = 365.25 / 12.0


def _months(m: float) -> pd.Timedelta:
    return pd.Timedelta(days=m * _DAYS_PER_MONTH)


@dataclass(frozen=True)
class Fold:
    train_start: pd.Timestamp
    train_end: pd.Timestamp
    test_start: pd.Timestamp
    test_end: pd.Timestamp


@dataclass(frozen=True)
class Block:
    start: pd.Timestamp
    end: pd.Timestamp
    index: int


def walk_forward_folds(
    t_min: pd.Timestamp,
    t_max: pd.Timestamp,
    *,
    train_months: float,
    test_months: float,
    step_months: float,
    scheme: str = "rolling",
    purge: pd.Timedelta = pd.Timedelta(0),
    max_folds: int | None = None,
) -> list[Fold]:
    """Rolling/anchored train->OOS folds with a purge gap at the seam.

    When the available history cannot fit the configured geometry, the windows
    are proportionally shrunk (floors: train >= 2 months, test >= 1 month) so
    short histories still produce evidence — the caller reports adaptation.
    """
    avail_months = (t_max - t_min) / pd.Timedelta(days=_DAYS_PER_MONTH)
    need = train_months + test_months
    if avail_months < need * 1.05:
        scale = max(avail_months * 0.9 / need, 1e-9)
        train_months = max(train_months * scale, 2.0)
        test_months = max(test_months * scale, 1.0)
        step_months = max(step_months * scale, 1.0)

    folds: list[Fold] = []
    train, test, step = _months(train_months), _months(test_months), _months(step_months)
    test_start = t_min + train + purge
    while test_start < t_max:
        test_end = min(test_start + test, t_max)
        if test_end <= test_start:
            break
        train_end = test_start - purge
        train_start = t_min if scheme == "anchored" else max(t_min, train_end - train)
        if train_end > train_start:
            folds.append(Fold(train_start, train_end, test_start, test_end))
        if max_folds is not None and len(folds) >= max_folds:
            break
        test_start = test_start + step
    return folds


def equal_time_blocks(
    t_min: pd.Timestamp,
    t_max: pd.Timestamp,
    n_blocks: int,
    *,
    embargo_frac: float = 0.0,
) -> list[Block]:
    """N contiguous equal-duration blocks with an embargo trimmed at both edges
    of every INTERIOR seam (the first block keeps its start, the last its end)."""
    n_blocks = max(2, int(n_blocks))
    span = (t_max - t_min) / n_blocks
    guard = span * float(embargo_frac)
    blocks: list[Block] = []
    for i in range(n_blocks):
        start = t_min + span * i
        end = t_min + span * (i + 1) if i < n_blocks - 1 else t_max
        if i > 0:
            start = start + guard
        if i < n_blocks - 1:
            end = end - guard
        if end > start:
            blocks.append(Block(start, end, i))
    return blocks


def was_adapted(requested_train: float, requested_test: float,
                t_min: pd.Timestamp, t_max: pd.Timestamp) -> bool:
    avail_months = (t_max - t_min) / pd.Timedelta(days=_DAYS_PER_MONTH)
    return avail_months < (requested_train + requested_test) * 1.05
