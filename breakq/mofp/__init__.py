"""MOFP — Multi-Objective Fitness & Penalty Engine.

A holistic *Health Supervisor* that defends strategy evolution against **Metric
Tunnel Vision** (Goodhart's Law): the failure mode where an optimizer maxes one
headline number (returns, Sharpe) while silently destroying other structural
pillars — win rate collapses, drawdowns deepen and lengthen, trade frequency
craters — leaving a strategy that is statistically "better" yet practically
untradeable.

MOFP refuses single-metric evaluation.  It has three interlocking sub-systems:

1. **Composite Fitness Score (0-100)** — :mod:`scoring`.  Blends three weighted
   categories, each from normalized sub-metrics, so a strategy can only score
   highly by being *balanced*:
       GROWTH               CAGR, profit factor
       CAPITAL PROTECTION   max-drawdown depth, drawdown duration (time-to-recover)
       OPERATIONAL HEALTH   win rate, avg R-multiple, trade frequency

2. **Trade-off Degradation Penalties (the Veto System)** — :mod:`penalties`.
   Given a *baseline* and a *new* result, it scores how far each pillar degraded
   beyond tolerance.  A degradation that coincides with a headline improvement
   (the Goodhart fingerprint) is amplified; the aggregate penalty discounts the
   fitness score and can flip the verdict to ``REJECTED``.

3. **Hard Kill-Switches (Operational Floors)** — :mod:`killswitch`.  Absolute
   gates (max-drawdown ruin, win-rate floor, toxic profit concentration,
   net-unprofitability) that force the score to 0 / ``NON_VIABLE`` regardless of
   how high PnL or Sharpe is.

:class:`MOFPEngine` (:mod:`engine`) wires these into one explainable
:class:`FitnessReport`; :mod:`report` renders it to a console and a
``mode="mofp"`` run workspace.  MOFP is a pure evaluator — it consumes any object
exposing ``.metrics`` / ``.trades`` (a ``BacktestResult`` or QSIM ``EvalResult``),
so it never re-implements or couples to the backtest engine.
"""
from .engine import (
    ACCEPTABLE,
    HEALTHY,
    NON_VIABLE,
    REJECTED,
    STATUSES,
    WEAK,
    FitnessReport,
    MOFPEngine,
)
from .killswitch import KillSwitch, any_triggered, evaluate_kill_switches
from .metrics import FitnessInputs, longest_drawdown_bars, profit_concentration
from .penalties import PenaltyReport, PillarPenalty, evaluate_penalties
from .report import render_console, render_markdown, write_workspace
from .scoring import CategoryScore, composite_score, grade, score_categories

__all__ = [
    # engine
    "MOFPEngine",
    "FitnessReport",
    "HEALTHY",
    "ACCEPTABLE",
    "WEAK",
    "REJECTED",
    "NON_VIABLE",
    "STATUSES",
    # inputs / metrics
    "FitnessInputs",
    "longest_drawdown_bars",
    "profit_concentration",
    # scoring
    "score_categories",
    "composite_score",
    "grade",
    "CategoryScore",
    # penalties
    "evaluate_penalties",
    "PenaltyReport",
    "PillarPenalty",
    # kill-switches
    "evaluate_kill_switches",
    "any_triggered",
    "KillSwitch",
    # rendering
    "render_console",
    "render_markdown",
    "write_workspace",
]
