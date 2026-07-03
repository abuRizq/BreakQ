"""Structured scan diagnostics — the raw material of the thinking system.

Every cycle the scanner evaluates each (symbol, strategy, direction) against a
chain of entry gates.  Historically only the *survivors* were visible; a cycle
with no qualifying setup collapsed into one dry line.  These structures capture
the full decision record instead: every gate that was checked, the observed
value, the required threshold, and whether it passed — so the narration layer
(`analyst.py`) can explain *why* the desk stood aside, not merely that it did.

Domain-pure: dataclasses over plain floats/strings, no IO, no pandas.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

# Terminal outcome of one (symbol, strategy, direction) evaluation.
REJECTED = "rejected"                # one or more entry gates failed
QUALIFIED = "qualified"              # emitted as a live signal this cycle
VETOED = "vetoed"                    # fired, but the fundamental/news gate said no
BELOW_MIN_SCORE = "below_min_score"  # fired, but the composite score was too weak
COOLDOWN = "cooldown"                # fired, but a recent duplicate suppressed it
DISABLED = "disabled"                # direction not permitted by config (allow_short)


@dataclass(frozen=True)
class GateCheck:
    """One entry-gate evaluation at one bar: what was required, what was
    observed, whether it passed, and a self-contained human explanation
    (``detail``) that carries the actual numbers."""
    name: str                    # machine key, e.g. "channel_break"
    label: str                   # short human phrase, e.g. "Donchian channel break"
    passed: bool
    detail: str                  # rendered explanation WITH the observed numbers
    value: float | None = None   # observed value (None when not scalar)
    threshold: float | None = None  # gate requirement (None when not scalar)


@dataclass
class SetupDiagnosis:
    """The full decision record for one (symbol, strategy, direction) at the
    evaluated bar: the gate chain plus the post-gate outcome (veto / min-score /
    cooldown / qualified)."""
    symbol: str
    strategy: str
    direction: str
    outcome: str                          # one of the module-level constants
    checks: list = field(default_factory=list)   # list[GateCheck], gate order
    score: float | None = None            # composite score, when it was computed
    grade: str = ""
    min_score: float | None = None
    veto_reason: str = ""

    @property
    def failed(self) -> list:
        return [c for c in self.checks if not c.passed]

    @property
    def gates_passed(self) -> int:
        return sum(1 for c in self.checks if c.passed)

    @property
    def gates_total(self) -> int:
        return len(self.checks)

    @property
    def blocker(self):
        """The primary failed gate (first in chain order), or None."""
        fails = self.failed
        return fails[0] if fails else None


@dataclass
class ScanDiagnostics:
    """Everything one scan cycle looked at and decided, ready to narrate.

    ``snapshots`` holds a small per-symbol feature snapshot of the evaluated
    bar (close / ema_trend / adx / rsi / vol_z / atr) so the narrator can
    describe overall market posture without touching the dataframes again.
    """
    timeframe: str = ""
    bar_ts: object = None                 # timestamp of the evaluated closed bar
    universe: tuple = ()                  # symbols the scan was asked to cover
    skipped: dict = field(default_factory=dict)     # symbol -> human reason
    snapshots: dict = field(default_factory=dict)   # symbol -> {feature: float}
    diagnoses: list = field(default_factory=list)   # list[SetupDiagnosis]

    @property
    def evaluated_symbols(self) -> list:
        return sorted({d.symbol for d in self.diagnoses})

    def by_outcome(self, outcome: str) -> list:
        return [d for d in self.diagnoses if d.outcome == outcome]

    def near_misses(self) -> list:
        """Rejected evaluations ordered most-promising-first (fewest failed
        gates, then most gates passed).  Direction-disabled entries are not
        near-misses — they were never candidates."""
        rejected = [d for d in self.diagnoses if d.outcome == REJECTED and d.checks]
        return sorted(rejected, key=lambda d: (len(d.failed), -d.gates_passed,
                                               d.symbol, d.direction))

    def fingerprint(self) -> tuple:
        """A cheap identity of this cycle's assessment: the evaluated bar plus
        every per-setup outcome and its blocking gate.  Two cycles with the same
        fingerprint would narrate the same analysis, so the narrator can say
        "unchanged" instead of repeating itself."""
        marks = tuple(sorted(
            (d.symbol, d.strategy, d.direction, d.outcome,
             d.blocker.name if d.blocker is not None else "")
            for d in self.diagnoses))
        return (str(self.bar_ts), marks, tuple(sorted(self.skipped)))


def finite(x) -> bool:
    """True when *x* is a real, finite number (guards NaN-laden warm-up bars)."""
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


__all__ = [
    "GateCheck", "SetupDiagnosis", "ScanDiagnostics", "finite",
    "REJECTED", "QUALIFIED", "VETOED", "BELOW_MIN_SCORE", "COOLDOWN", "DISABLED",
]
