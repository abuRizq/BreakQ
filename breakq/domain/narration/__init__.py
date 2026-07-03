"""Narrative intelligence: structured scan diagnostics + the MarketAnalyst
journal composer.  Domain-pure (no IO); the scanner records *why* every
(symbol, strategy, direction) was or wasn't traded, and the analyst renders
those records — plus sizing/guard arithmetic — as a professional first-person
journal for the session log."""
from .diagnostics import (
    BELOW_MIN_SCORE, COOLDOWN, DISABLED, QUALIFIED, REJECTED, VETOED,
    GateCheck, ScanDiagnostics, SetupDiagnosis, finite,
)
from .analyst import MarketAnalyst

__all__ = [
    "GateCheck", "ScanDiagnostics", "SetupDiagnosis", "MarketAnalyst", "finite",
    "REJECTED", "QUALIFIED", "VETOED", "BELOW_MIN_SCORE", "COOLDOWN", "DISABLED",
]
