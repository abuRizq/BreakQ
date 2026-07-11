"""Suite protocol + the gate/report vocabulary.

A *gate* is one machine-checkable comparison: ``{key, verdict, value,
threshold, op, message}`` (+ an optional structured suggestion — the
directional remedy an optimizer can act on).  A *suite* turns kernel records
into gates and a calibrated 0-100 score; the verdict engine folds the suites.

Verdict vocabulary (per gate / per suite): ``PASS`` / ``WARN`` / ``FAIL`` /
``SKIP``.  A suite whose evidence is insufficient reports SKIP with
``inconclusive=True`` — the verdict engine escalates that to INCONCLUSIVE when
the suite is critical.
"""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:  # pragma: no cover - typing only
    from breakq.shared.config import EngineConfig, ValidationBudgetConfig
    from ..kernel.service import ExecutionService
    from ..kernel.tasks import EvalRecord, TaskSpec

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"
SKIP = "SKIP"

_RANK = {FAIL: 0, WARN: 1, PASS: 2, SKIP: 3}


def clip01(x: float) -> float:
    if not math.isfinite(x):
        return 0.0
    return min(1.0, max(0.0, x))


@dataclass
class Suggestion:
    """A structured, directional remedy tied to a failed/warned gate."""
    target: str        # a dotted config path, or a named lever ("history", "universe")
    direction: str     # "raise" | "lower" | "widen" | "shrink" | "investigate"
    reason: str        # "<suite>/<gate>"
    text: str          # one human sentence

    def to_dict(self) -> dict:
        return {"target": self.target, "direction": self.direction,
                "reason": self.reason, "text": self.text}


@dataclass
class Gate:
    key: str
    verdict: str
    value: float | None
    threshold: float | None
    op: str
    message: str
    suggestion: Suggestion | None = None

    def to_dict(self) -> dict:
        out = {
            "key": self.key, "verdict": self.verdict,
            "value": None if self.value is None or not math.isfinite(self.value)
            else round(float(self.value), 6),
            "threshold": self.threshold, "op": self.op, "message": self.message,
        }
        if self.suggestion is not None:
            out["suggestion"] = self.suggestion.to_dict()
        return out


def banded_gate(key: str, value: float, *, op: str = ">=", pass_at: float,
                warn_at: float | None = None, unit: str = "",
                suggestion: Suggestion | None = None) -> Gate:
    """PASS/WARN/FAIL by comparing ``value`` against banded thresholds.

    ``op=">="``: PASS when value >= pass_at, WARN when >= warn_at, else FAIL.
    ``op="<="`` mirrors.  A NaN value FAILs (evidence that cannot be computed
    cannot pass a gate) with an explicit message.
    """
    if value is None or not math.isfinite(value):
        return Gate(key, FAIL, None, pass_at, op,
                    f"{key} is not computable on this run", suggestion)
    if op == ">=":
        ok, warn = value >= pass_at, (warn_at is not None and value >= warn_at)
    elif op == "<=":
        ok, warn = value <= pass_at, (warn_at is not None and value <= warn_at)
    else:
        raise ValueError(f"unsupported gate op {op!r}")
    verdict = PASS if ok else (WARN if warn else FAIL)
    msg = f"{key} {value:.4g}{unit} {op} {pass_at:.4g}{unit}"
    if not ok:
        msg += f" not met ({'WARN band' if warn else 'FAIL'})"
    return Gate(key, verdict, float(value), float(pass_at), op, msg,
                None if ok else suggestion)


def fold_gates(gates: list[Gate]) -> str:
    if not gates:
        return SKIP
    worst = min((g.verdict for g in gates), key=lambda v: _RANK.get(v, 3))
    return worst if worst != SKIP else SKIP


@dataclass
class SuiteReport:
    suite: str
    verdict: str
    score: float                      # 0-100, calibrated per suite
    gates: list[Gate] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    details: dict = field(default_factory=dict)    # machine tier only
    reasons: list[str] = field(default_factory=list)
    kill_switches: list[str] = field(default_factory=list)
    inconclusive: bool = False
    elapsed_s: float = 0.0

    def summary(self) -> dict:
        return {
            "suite": self.suite, "verdict": self.verdict,
            "score": round(float(self.score), 2),
            "gates": [g.to_dict() for g in self.gates],
            "metrics": self.metrics, "reasons": self.reasons,
            "kill_switches": self.kill_switches,
            "inconclusive": self.inconclusive,
        }

    def to_dict(self) -> dict:
        out = self.summary()
        out["details"] = self.details
        out["elapsed_s"] = round(self.elapsed_s, 3)
        return out


def skip_report(suite: str, reason: str, *, inconclusive: bool = False) -> SuiteReport:
    return SuiteReport(suite=suite, verdict=SKIP, score=0.0, reasons=[reason],
                       inconclusive=inconclusive)


@dataclass
class RunContext:
    """Everything a suite needs: config, budget, the kernel, the baseline."""
    cfg: "EngineConfig"
    budget: "ValidationBudgetConfig"
    service: "ExecutionService"
    baseline: "EvalRecord"
    level: str
    timeframe: str
    calendar: str
    root_seed: int
    n_trials: dict = field(default_factory=dict)   # declared/ledger/grid/effective
    extras: dict = field(default_factory=dict)     # cross-suite shared inputs

    @property
    def vcfg(self):
        return self.cfg.validation

    @property
    def bars_per_year(self) -> float:
        from breakq.shared.timeframes import bars_per_year

        return float(bars_per_year(self.timeframe, self.calendar))

    def baseline_returns(self) -> np.ndarray:
        r = self.baseline.returns
        return r.astype(float) if r is not None else np.empty(0)

    def seed_for(self, *scope) -> int:
        """A stable child seed for (suite, kind, index...) — fixed at plan time."""
        import hashlib

        digest = hashlib.sha256(
            (":".join(str(s) for s in (self.root_seed, *scope))).encode()
        ).digest()
        return int.from_bytes(digest[:8], "little") % (2 ** 63)


class Suite(ABC):
    """Two-phase protocol: ``plan()`` -> kernel executes -> ``evaluate()``.

    ``evaluate`` receives the records for exactly the tasks ``plan`` returned,
    in the same order.  A suite that needs no extra evaluations (it reads the
    baseline) returns an empty plan.
    """

    name: str = "base"
    critical: bool = False

    def __init__(self, ctx: RunContext):
        self.ctx = ctx

    def plan(self) -> list["TaskSpec"]:
        return []

    def plan_followup(self, records: list["EvalRecord"]) -> list["TaskSpec"]:
        """Optional second wave, planned AFTER the first wave's records exist
        (e.g. 2-D response surfaces around the most sensitive parameter pair).
        ``evaluate`` receives first-wave + follow-up records concatenated."""
        return []

    @abstractmethod
    def evaluate(self, records: list["EvalRecord"]) -> SuiteReport:
        ...
