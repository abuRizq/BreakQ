"""QSIM — the Quantitative Stress-test & Structural Immunity Matrix.

An executive-level firewall against illusory profits and curve-fitting.  Four
engines run the *exact same* backtest pipeline (the project's core invariant)
under adversarial transformations of its inputs and emit a structured
PASS / WARN / FAIL verdict:

    1. ParameterPerturbationEngine  (perturbation.py) — the Fragility Scanner.
       Perturbs the optimized parameters within a noise envelope and proves the
       edge sits on a robust mathematical *plateau*, not an over-fit *needle*.
    2. WalkForwardValidator         (walkforward.py)  — the Lookahead Detector.
       Slices history into rolling out-of-sample windows and measures Sharpe
       degradation; an extreme IS->OOS collapse hard-fails the strategy.
    3. LeaveOneOutIsolator          (loo.py)          — the Asset-Bias Shield.
       Re-runs the book dropping each asset in turn; guarantees the alpha is
       distributed and not hijacked by an anomalous surge in one symbol.
    4. SignificanceGate             (significance.py) — the Noise Filter.
       Rejects any strategy or leg whose trade count / t-statistic is too small
       to distinguish edge from luck.

`QSIMMatrix` (matrix.py) orchestrates the four and aggregates them into a single
Structural-Immunity verdict; `report.py` renders the result to the console and
to the run-workspace machine/agent/human tiers.
"""
from __future__ import annotations

from .harness import EvalResult, QSIMHarness, build_strategies, numeric_params
from .loo import LeaveOneOutIsolator
from .matrix import QSIMMatrix, QSIMReport
from .perturbation import ParameterPerturbationEngine
from .report import render_console, write_workspace
from .result import VERDICTS, EngineReport, Verdict, worst_verdict
from .significance import SignificanceGate
from .walkforward import WalkForwardValidator

__all__ = [
    "QSIMHarness",
    "EvalResult",
    "build_strategies",
    "numeric_params",
    "ParameterPerturbationEngine",
    "WalkForwardValidator",
    "LeaveOneOutIsolator",
    "SignificanceGate",
    "QSIMMatrix",
    "QSIMReport",
    "EngineReport",
    "Verdict",
    "VERDICTS",
    "worst_verdict",
    "render_console",
    "write_workspace",
]
