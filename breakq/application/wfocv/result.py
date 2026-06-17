"""Shared verdict vocabulary + the deterministic institutional grading rule.

The per-engine PASS / WARN / FAIL / SKIP vocabulary and the :class:`EngineReport`
container are **reused verbatim** from the robustness kernel
(:mod:`breakq.application.robustness.result`) — one source of truth for the
firewall verdict language.  WFO-CV adds a richer 5-level *final* verdict for the
investment committee, derived deterministically from the three gate verdicts and
a composite robustness index — leaving zero ambiguity, as the brief requires.
"""
from __future__ import annotations

# Reuse the shared robustness-kernel verdict primitives (zero duplication).
from ..robustness.result import (  # noqa: F401
    FAIL,
    PASS,
    SKIP,
    WARN,
    EngineReport,
    Verdict,
    skip_report,
    worst_verdict,
)

# ── final institutional verdict (worst gate is a hard ceiling) ──────────────
INSTITUTIONAL = "INSTITUTIONAL_GRADE"
ROBUST = "ROBUST"
DEPLOYABLE = "DEPLOYABLE"
WEAK = "WEAK"
OVERFIT = "OVERFIT"
INCONCLUSIVE = "INCONCLUSIVE"

# Best -> worst, for any ordering UI needs.
FINAL_VERDICTS = (INSTITUTIONAL, ROBUST, DEPLOYABLE, WEAK, OVERFIT, INCONCLUSIVE)


def grade(worst: Verdict, index: float, *, institutional_floor: float = 80.0,
          robust_floor: float = 65.0, deployable_floor: float = 50.0,
          overfit_ceiling: float = 35.0) -> str:
    """Map (worst gate verdict, composite robustness index 0-100) -> final verdict.

    The worst gate is a hard ceiling — no amount of strength elsewhere lifts a
    strategy that FAILed a temporal gate above WEAK — and the index then bands
    the result within that ceiling.  Fully deterministic.
    """
    if worst == SKIP:
        return INCONCLUSIVE
    if worst == FAIL:
        return OVERFIT if index < overfit_ceiling else WEAK
    if worst == WARN:
        return DEPLOYABLE if index >= deployable_floor else WEAK
    # worst == PASS
    if index >= institutional_floor:
        return INSTITUTIONAL
    if index >= robust_floor:
        return ROBUST
    if index >= deployable_floor:
        return DEPLOYABLE
    return WEAK


def is_deployable(final: str) -> bool:
    """Whether the final verdict clears the bar for (paper) deployment."""
    return final in (INSTITUTIONAL, ROBUST, DEPLOYABLE)
