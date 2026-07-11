"""The unified verdict engine.

Folds the executed suites into one deterministic verdict with full provenance:

- composite score = weight-renormalized mean of executed suite scores
  (skipped suites drop out and renormalize);
- any suite FAIL caps the composite at ``fail_score_cap`` (< the provisional
  floor, so a FAIL can never band above REJECTED);
- a WARN in a *critical* suite (significance / overfit / temporal) caps it at
  ``critical_warn_cap`` (< the certified floor);
- a tripped kill-switch floors everything to 0 -> **VETOED**;
- a critical suite that could not gather enough evidence -> **INCONCLUSIVE**.

Bands: CERTIFIED / APPROVED / PROVISIONAL / REJECTED (+ VETOED, INCONCLUSIVE).
Exit codes (CI contract): 0 = CERTIFIED|APPROVED, 2 = PROVISIONAL,
1 = REJECTED|VETOED, 3 = INCONCLUSIVE, 4 = runtime error.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .suites.base import FAIL, SKIP, WARN, SuiteReport

CERTIFIED = "CERTIFIED"
APPROVED = "APPROVED"
PROVISIONAL = "PROVISIONAL"
REJECTED = "REJECTED"
VETOED = "VETOED"
INCONCLUSIVE = "INCONCLUSIVE"

FINAL_VERDICTS = (CERTIFIED, APPROVED, PROVISIONAL, REJECTED, VETOED, INCONCLUSIVE)

EXIT_CODES = {CERTIFIED: 0, APPROVED: 0, PROVISIONAL: 2,
              REJECTED: 1, VETOED: 1, INCONCLUSIVE: 3}

_DEPLOYABLE = (CERTIFIED, APPROVED)


@dataclass
class FinalVerdict:
    verdict: str
    score: float
    reasons: list[str] = field(default_factory=list)
    kill_switches: list[str] = field(default_factory=list)
    caps_applied: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.verdict, 1)

    @property
    def passed(self) -> bool:
        return self.verdict in _DEPLOYABLE


def _suite_weight(name: str, weights) -> float:
    return float(getattr(weights, name, 0.0))


def fold(reports: list[SuiteReport], vcfg) -> FinalVerdict:
    """``vcfg`` is the ``ValidationVerdictConfig``."""
    executed = [r for r in reports if r.verdict != SKIP]
    reasons: list[str] = []
    caps: list[str] = []

    kills = [k for r in reports for k in r.kill_switches]
    critical = set(vcfg.critical_suites)

    # Composite score over executed suites.
    total_w = sum(_suite_weight(r.suite, vcfg.weights) for r in executed)
    if executed and total_w > 0:
        score = sum(r.score * _suite_weight(r.suite, vcfg.weights)
                    for r in executed) / total_w
    else:
        score = 0.0

    has_fail = any(r.verdict == FAIL for r in executed)
    critical_warn = any(r.verdict == WARN and r.suite in critical for r in executed)
    critical_inconclusive = [r.suite for r in reports
                             if r.inconclusive and r.suite in critical]

    for r in reports:
        head = f"{r.suite}: {r.verdict} ({r.score:.0f})"
        if r.reasons:
            head += " — " + r.reasons[0]
        reasons.append(head)

    if kills:
        return FinalVerdict(VETOED, 0.0, reasons, kills,
                            ["kill-switch floors score to 0"])
    # A conclusive FAIL outranks missing evidence: a strategy that failed a
    # gate is REJECTED even when another critical suite could not be judged.
    if critical_inconclusive and not has_fail:
        return FinalVerdict(
            INCONCLUSIVE, round(min(score, vcfg.critical_warn_cap), 2), reasons, [],
            [f"critical suite(s) inconclusive: {', '.join(critical_inconclusive)}"])
    if not executed:
        return FinalVerdict(INCONCLUSIVE, 0.0,
                            ["no suite produced evidence"], [], [])

    if has_fail and score > vcfg.fail_score_cap:
        score = vcfg.fail_score_cap
        caps.append(f"suite FAIL caps score at {vcfg.fail_score_cap:.0f}")
    if critical_warn and score > vcfg.critical_warn_cap:
        score = vcfg.critical_warn_cap
        caps.append(f"critical-suite WARN caps score at {vcfg.critical_warn_cap:.0f}")

    score = round(score, 2)
    if has_fail or score < vcfg.provisional_floor:
        verdict = REJECTED
    elif score >= vcfg.certified_floor and not critical_warn:
        verdict = CERTIFIED
    elif score >= vcfg.approved_floor:
        verdict = APPROVED
    else:
        verdict = PROVISIONAL
    return FinalVerdict(verdict, score, reasons, [], caps)
