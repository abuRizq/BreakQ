"""The canonical verdict vocabulary shared by every robustness protocol.

Every engine (across QSIM, WFO-CV and any future protocol) returns an
:class:`EngineReport` with one of three ordered verdicts.  Keeping the vocabulary
in one place lets a protocol aggregate a heterogeneous set of engines into a
single verdict with a well-defined "worst wins" rule — and means the protocols
need not cross-import one another for it.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# Ordered worst -> best.  A matrix's overall verdict is the worst of its parts.
PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"
SKIP = "SKIP"   # engine disabled or not evaluable (excluded from the worst-wins fold)

Verdict = str
VERDICTS = (FAIL, WARN, PASS, SKIP)

# Severity rank used for the "worst wins" fold (SKIP is neutral).
_RANK = {FAIL: 0, WARN: 1, PASS: 2, SKIP: 3}


def worst_verdict(verdicts) -> Verdict:
    """The most severe non-SKIP verdict; SKIP if every input is SKIP."""
    real = [v for v in verdicts if v != SKIP]
    if not real:
        return SKIP
    return min(real, key=lambda v: _RANK.get(v, 0))


@dataclass
class EngineReport:
    """The structured output of a single robustness engine."""

    engine: str                 # human name, e.g. "Parameter Perturbation"
    key: str                    # stable machine key, e.g. "perturbation"
    verdict: Verdict            # PASS / WARN / FAIL / SKIP
    score: float                # robustness score in [0, 1] (higher = more immune)
    headline: str               # one-line plain-text summary
    metrics: dict = field(default_factory=dict)   # compact scalar telemetry (agent tier)
    details: dict = field(default_factory=dict)    # full granular data (machine tier)
    reasons: list = field(default_factory=list)    # why the verdict was assigned

    @property
    def passed(self) -> bool:
        return self.verdict == PASS

    @property
    def failed(self) -> bool:
        return self.verdict == FAIL

    def summary(self) -> dict:
        """Compact, agent-tier-friendly view (no bulky `details`)."""
        return {
            "engine": self.engine,
            "key": self.key,
            "verdict": self.verdict,
            "score": round(float(self.score), 4),
            "headline": self.headline,
            "metrics": self.metrics,
            "reasons": self.reasons,
        }

    def to_dict(self) -> dict:
        d = self.summary()
        d["details"] = self.details
        return d


def skip_report(engine: str, key: str, reason: str) -> EngineReport:
    return EngineReport(
        engine=engine, key=key, verdict=SKIP, score=0.0,
        headline=f"skipped: {reason}", reasons=[reason],
    )
