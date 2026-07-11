"""The ValidationReport tree — one typed object, three serializations.

``summary()`` is the agent tier (compact, what the optimizer loop reads and
what ``--json`` embeds); ``to_dict()`` is the machine tier (adds per-suite
``details``).  The human tier renders from the same object (markdown.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..suites.base import FAIL, WARN, SuiteReport
from ..verdict import FinalVerdict

SCHEMA = "validation/1"


@dataclass
class ValidationReport:
    final: FinalVerdict
    suites: list[SuiteReport]
    level: str
    mode: str = "single"
    context: dict = field(default_factory=dict)
    baseline: dict = field(default_factory=dict)
    n_trials: dict = field(default_factory=dict)
    budget: dict = field(default_factory=dict)
    candidates: list | None = None       # grid mode
    search: dict | None = None           # grid mode (PBO / RC / SPA verdicts)
    created: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    elapsed_s: float = 0.0

    # ── convenience ──────────────────────────────────────────────────────────
    @property
    def final_verdict(self) -> str:
        return self.final.verdict

    @property
    def score(self) -> float:
        return self.final.score

    @property
    def exit_code(self) -> int:
        return self.final.exit_code

    @property
    def passed(self) -> bool:
        return self.final.passed

    def _flat_gates(self, verdict: str) -> list[dict]:
        out = []
        for suite in self.suites:
            for gate in suite.gates:
                if gate.verdict == verdict:
                    row = {"suite": suite.suite, "gate": gate.key,
                           "value": gate.to_dict()["value"],
                           "threshold": gate.threshold,
                           "message": gate.message}
                    out.append(row)
        return out

    def failures(self) -> list[dict]:
        return self._flat_gates(FAIL)

    def warnings(self) -> list[dict]:
        return self._flat_gates(WARN)

    def suggestions(self) -> list[dict]:
        out = []
        for suite in self.suites:
            for gate in suite.gates:
                if gate.suggestion is not None and gate.verdict in (FAIL, WARN):
                    out.append(gate.suggestion.to_dict())
        return out

    def kill_switches(self) -> list[str]:
        return [k for s in self.suites for k in s.kill_switches]

    # ── serializations ───────────────────────────────────────────────────────
    def summary(self) -> dict:
        out = {
            "schema": SCHEMA,
            "mode": self.mode,
            "final_verdict": self.final.verdict,
            "score": self.final.score,
            "level": self.level,
            "created": self.created,
            "elapsed_s": round(self.elapsed_s, 2),
            "context": self.context,
            "baseline": self.baseline,
            "suites": {s.suite: s.summary() for s in self.suites},
            "failures": self.failures(),
            "warnings": self.warnings(),
            "kill_switches": self.kill_switches(),
            "suggestions": self.suggestions(),
            "caps_applied": self.final.caps_applied,
            "reasons": self.final.reasons,
            "n_trials": self.n_trials,
            "budget": self.budget,
        }
        if self.candidates is not None:
            out["candidates"] = self.candidates
        if self.search is not None:
            out["search"] = self.search
        return out

    def to_dict(self) -> dict:
        out = self.summary()
        out["suites"] = {s.suite: s.to_dict() for s in self.suites}
        return out
