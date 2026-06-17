"""Null-object for the LedgerSink port.

A no-op sink implementing the same API as the real infrastructure
``LedgerWriter``, so application use-cases can default to it without depending
on infrastructure (and callers never need ``if ledger is not None``).
"""
from __future__ import annotations


class NullLedgerWriter:
    """No-op ledger sink for when ledger output is disabled."""

    def write(self, row: dict) -> None:  # noqa: ARG002
        pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    @property
    def rows_written(self) -> int:
        return 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
