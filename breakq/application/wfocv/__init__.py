"""WFO-CV — the Hybrid Cross-Validation & Temporal Isolation Engine.

A statistically rigorous, institutional-grade validation protocol layered above a
single backtest.  Three engines re-run the *exact same* production pipeline (the
project's no-lookahead / one-pipeline invariant) under adversarial temporal
regimes on REAL historical data, and a fourth synthesizes them into a board-ready
verdict:

    1. OverlappingWalkForward (walkforward.py) — the Temporal Validator.
       Overlapping rolling/expanding 24m→6m train→OOS folds; the edge must hold
       positive expectancy across sequential, unseen market phases.
    2. PurgedCVBiasAudit      (purged_cv.py)   — Purged K-fold + Bias Audit.
       Purged/embargoed OOS folds plus the Probabilistic & Deflated Sharpe Ratio
       (sample-length, tail-shape and multiple-testing haircuts).
    3. CombinatorialPurgedCV  (cpcv.py)        — the Path Simulator.
       Recombines purged real OOS blocks into hundreds-to-thousands of synthetic
       trajectories and reports the out-of-sample Sharpe / Max-DD *distribution*.
    4. tearsheet.py — the Institutional Reporting & Audit Engine: console table,
       narrative memo, and a self-contained HTML executive tear-sheet.

`WFOCVProtocol` (protocol.py) orchestrates them into one deterministic 5-level
verdict — INSTITUTIONAL_GRADE / ROBUST / DEPLOYABLE / WEAK / OVERFIT — leaving
zero ambiguity for the investment committee.
"""
from __future__ import annotations

from .cpcv import CombinatorialPurgedCV
from .harness import EvalResult, WFOCVHarness, build_strategies
from .protocol import WFOCVProtocol, WFOCVReport
from .purged_cv import PurgedCVBiasAudit
from .result import (
    DEPLOYABLE,
    FINAL_VERDICTS,
    INSTITUTIONAL,
    OVERFIT,
    ROBUST,
    WEAK,
    EngineReport,
    grade,
)
from .tearsheet import build_tearsheet_html, render_console, render_markdown, write_workspace
from .walkforward import OverlappingWalkForward

__all__ = [
    "WFOCVHarness",
    "EvalResult",
    "build_strategies",
    "OverlappingWalkForward",
    "PurgedCVBiasAudit",
    "CombinatorialPurgedCV",
    "WFOCVProtocol",
    "WFOCVReport",
    "EngineReport",
    "grade",
    "render_console",
    "render_markdown",
    "build_tearsheet_html",
    "write_workspace",
    "INSTITUTIONAL",
    "ROBUST",
    "DEPLOYABLE",
    "WEAK",
    "OVERFIT",
    "FINAL_VERDICTS",
]
