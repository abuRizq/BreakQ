"""Analytical Vector JSONL Ledger package.

Exports the core writer, snapshot builders, reader utilities, and schema
types needed by the rest of the BreakQ engine.
"""
from .reader import (
    filter_by_state,
    load_raw,
    reconstruct_ledger,
    signal_features_df,
    terminal_outcomes_df,
)
from breakq.domain.identity import generate_signal_id
from breakq.domain.telemetry.schema import SCHEMA_VERSION, SignalRow, UpdateRow
from breakq.domain.telemetry.snapshot import (
    build_blocked_update,
    build_filled_update,
    build_signal_row,
    build_terminal_update,
    build_tp1_update,
    build_trailing_update,
)
from .writer import LedgerWriter, NullLedgerWriter

__all__ = [
    # writer
    "LedgerWriter",
    "NullLedgerWriter",
    # snapshot builders
    "build_blocked_update",
    "build_filled_update",
    "build_signal_row",
    "build_terminal_update",
    "build_tp1_update",
    "build_trailing_update",
    "generate_signal_id",
    # reader
    "filter_by_state",
    "load_raw",
    "reconstruct_ledger",
    "signal_features_df",
    "terminal_outcomes_df",
    # schema
    "SCHEMA_VERSION",
    "SignalRow",
    "UpdateRow",
]
