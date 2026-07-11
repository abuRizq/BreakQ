"""Optimizer-ledger integration: the REAL multiple-testing trial count.

The closed-loop optimizer records every trial in
``runs/optimizer/ledger.jsonl`` (one JSON object per line, keyed by the
canonical sorted ``PARAM=VALUE`` string).  The DSR's ``n_trials`` should
reflect that actual search breadth — a fixed default understates the haircut
after a long campaign.  ``effective_trials`` folds together: the declared
config value, the ledger's distinct-trial count, and (in grid mode) the grid
size — whichever is largest.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("breakq.validation.ledger")


def ledger_trial_count(runs_dir: str | Path) -> int:
    """Distinct trials recorded by the optimizer loop (0 when absent)."""
    path = Path(runs_dir) / "optimizer" / "ledger.jsonl"
    if not path.exists():
        return 0
    keys: set[str] = set()
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = row.get("key") or row.get("params")
                if key is None:
                    continue
                if not isinstance(key, str):
                    key = json.dumps(key, sort_keys=True, default=str)
                keys.add(key)
    except OSError as exc:
        log.warning("validation: cannot read optimizer ledger (%s)", exc)
        return 0
    return len(keys)


def effective_trials(declared: int, ledger: int, grid: int | None) -> dict:
    """The n_trials provenance bundle carried in the report/envelope."""
    effective = max(int(declared or 0), int(ledger or 0), int(grid or 0))
    return {"declared": int(declared or 0), "ledger": int(ledger or 0),
            "grid": grid, "effective": effective}
