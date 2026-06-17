"""The Robustness Framework — the unified validation layer.

This package is two things in one:

1. **The robustness kernel** — the shared abstractions the individual validation
   protocols (QSIM, WFO-CV) build on: the single source of truth for the firewall
   verdict vocabulary (:mod:`result`), the decoupled backtest-evaluation view +
   shared harness plumbing (:mod:`harness`), and the protocol-level
   baseline-snapshot helper (:mod:`protocol`).  The concrete protocols subclass /
   re-export from here, so they no longer cross-import one another.

2. **The unified facade** — :class:`~breakq.application.robustness.framework.RobustnessFramework`
   runs QSIM (structural immunity), MOFP (holistic health) and WFO-CV (temporal
   isolation) over one universe and folds their heterogeneous verdicts into a
   single deterministic 6-level :class:`RobustnessReport`
   (CERTIFIED / ROBUST / CONDITIONAL / FRAGILE / NON_VIABLE / INCONCLUSIVE).

Depends only on ``breakq.domain`` + ``breakq.shared`` (via the backtest use case)
and the three protocol packages (which depend back on the kernel); imports
nothing from infrastructure or interface.  The facade imports the protocols
lazily, so importing this package never triggers a protocol import cycle.
"""
from __future__ import annotations

from .framework import (
    CERTIFIED,
    CONDITIONAL,
    FINAL_VERDICTS,
    FRAGILE,
    INCONCLUSIVE,
    NON_VIABLE,
    PROTOCOLS,
    ROBUST,
    GateResult,
    RobustnessFramework,
    RobustnessReport,
)
from .harness import (
    BaseHarness,
    EvalResult,
    build_strategies,
    numeric_params,
)
from .protocol import baseline_snapshot
from .report import render_console, render_markdown, write_workspace
from .result import (
    FAIL,
    PASS,
    SKIP,
    VERDICTS,
    WARN,
    EngineReport,
    Verdict,
    skip_report,
    worst_verdict,
)

__all__ = [
    # result vocabulary
    "PASS",
    "WARN",
    "FAIL",
    "SKIP",
    "Verdict",
    "VERDICTS",
    "worst_verdict",
    "EngineReport",
    "skip_report",
    # harness kernel
    "BaseHarness",
    "EvalResult",
    "build_strategies",
    "numeric_params",
    # protocol helpers
    "baseline_snapshot",
    # unified framework
    "RobustnessFramework",
    "RobustnessReport",
    "GateResult",
    "CERTIFIED",
    "ROBUST",
    "CONDITIONAL",
    "FRAGILE",
    "NON_VIABLE",
    "INCONCLUSIVE",
    "FINAL_VERDICTS",
    "PROTOCOLS",
    # rendering
    "render_console",
    "render_markdown",
    "write_workspace",
]
