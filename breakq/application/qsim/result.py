"""Shared verdict vocabulary for the QSIM engines.

Every engine returns an :class:`EngineReport` with one of three ordered
verdicts.  The vocabulary now lives in the robustness kernel
(:mod:`breakq.application.robustness.result`) — the single source of truth shared
across protocols — and is re-exported verbatim here so the existing
``breakq.application.qsim.result`` import path stays stable.
"""
from __future__ import annotations

from ..robustness.result import (  # noqa: F401
    FAIL,
    PASS,
    SKIP,
    VERDICTS,
    WARN,
    EngineReport,
    Verdict,
    _RANK,
    skip_report,
    worst_verdict,
)

__all__ = [
    "PASS",
    "WARN",
    "FAIL",
    "SKIP",
    "Verdict",
    "VERDICTS",
    "worst_verdict",
    "EngineReport",
    "skip_report",
]
