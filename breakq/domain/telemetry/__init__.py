"""Telemetry: pure builders for the analytical-ledger JSONL rows.

Schema types + row builders that turn domain objects (Signal/Position/Trade)
into self-contained, causal JSONL dicts, plus the ``NullLedgerWriter`` no-op
sink. No IO — the real file writer/reader live in
``breakq.infrastructure.ledger``.
"""
from .sink import NullLedgerWriter

__all__ = ["NullLedgerWriter"]
