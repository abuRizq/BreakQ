"""Analysis utilities for reading and reconstructing JSONL ledger files.

The primary entry point is ``reconstruct_ledger()`` which joins Phase 1
signal rows with their Phase 2 update rows on ``signal_id``, producing a
single flat DataFrame suitable for feature engineering, ML training, and
performance attribution.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)


def load_raw(path: str | Path) -> list[dict]:
    """Load all rows from a JSONL ledger file as a list of dicts."""
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                log.warning("skipping malformed line %d in %s", lineno, path)
    return rows


def reconstruct_ledger(path: str | Path) -> pd.DataFrame:
    """Load a JSONL ledger and join signal rows with their update rows.

    Returns a single DataFrame where each row is a fully-resolved signal
    lifecycle: features from Phase 1 + execution outcomes from Phase 2.
    No lookahead bias: features are frozen at signal generation time.
    """
    rows = load_raw(path)
    if not rows:
        return pd.DataFrame()

    signals: dict[str, dict] = {}
    updates: dict[str, list[dict]] = {}

    for row in rows:
        meta = row.get("meta", {})
        sid = meta.get("signal_id", "")
        if not sid:
            continue
        if meta.get("row_type") == "signal":
            signals[sid] = row
        else:
            updates.setdefault(sid, []).append(row)

    records = []
    for sid, sig in signals.items():
        # Flatten the signal row
        flat = pd.json_normalize(sig, sep="_").iloc[0].to_dict()

        # Apply updates in chronological order
        for upd in updates.get(sid, []):
            if "lifecycle" in upd:
                lc = upd["lifecycle"]
                flat["lifecycle_state"] = lc.get("state")
                if "state_ts" in lc:
                    flat["lifecycle_state_ts"] = lc["state_ts"]
                if lc.get("veto_reason"):
                    flat["lifecycle_veto_reason"] = lc["veto_reason"]

            for block in ("sizing", "execution"):
                if block in upd:
                    upd_flat = pd.json_normalize({block: upd[block]}, sep="_").iloc[0]
                    for k, v in upd_flat.items():
                        flat[k] = v

        records.append(flat)

    return pd.DataFrame(records)


def filter_by_state(df: pd.DataFrame, *states: str) -> pd.DataFrame:
    """Filter a reconstructed ledger to rows matching any of the given states."""
    return df[df["lifecycle_state"].isin(states)]


def signal_features_df(path: str | Path) -> pd.DataFrame:
    """Load only Phase 1 signal rows and flatten their features for ML.

    This is a convenience function for feature engineering that excludes
    all Phase 2 update rows.
    """
    rows = load_raw(path)
    signal_rows = [r for r in rows if r.get("meta", {}).get("row_type") == "signal"]
    if not signal_rows:
        return pd.DataFrame()
    return pd.json_normalize(signal_rows, sep="_")


def terminal_outcomes_df(path: str | Path) -> pd.DataFrame:
    """Load only terminal CLOSED update rows for outcome analysis."""
    rows = load_raw(path)
    closed = [
        r for r in rows
        if r.get("meta", {}).get("row_type") == "update"
        and r.get("lifecycle", {}).get("state") == "CLOSED"
    ]
    if not closed:
        return pd.DataFrame()
    return pd.json_normalize(closed, sep="_")
