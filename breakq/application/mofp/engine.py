"""MOFP orchestrator — the Health Supervisor.

:class:`MOFPEngine.evaluate` distils a backtest into :class:`FitnessInputs`,
scores the three fitness categories into a 0-100 composite, runs the absolute
kill-switches, and (when a baseline is supplied) applies the trade-off
degradation penalties.  The pieces combine with a strict precedence:

    1. Any hard kill-switch trips      -> status NON_VIABLE, score 0.
    2. Else apply the penalty discount -> if the aggregate trade-off penalty
       crosses the reject threshold     -> status REJECTED.
    3. Else band the (discounted) score -> HEALTHY / ACCEPTABLE / WEAK.

The result is a :class:`FitnessReport` that explains *exactly why* a strategy was
deemed healthy or why a specific trade-off was rejected.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from breakq.shared.config import MOFPConfig
from .killswitch import KillSwitch, any_triggered, evaluate_kill_switches
from .metrics import FitnessInputs
from .penalties import PenaltyReport, evaluate_penalties
from .scoring import composite_score, grade, score_categories

# Status vocabulary (ordered worst -> best for the human eye).
NON_VIABLE = "NON_VIABLE"   # a hard floor was breached; score forced to 0
REJECTED = "REJECTED"       # an unbalanced trade-off vs. baseline was vetoed
WEAK = "WEAK"               # viable but below the acceptable band
ACCEPTABLE = "ACCEPTABLE"   # tradeable
HEALTHY = "HEALTHY"         # robust on every pillar

STATUSES = (NON_VIABLE, REJECTED, WEAK, ACCEPTABLE, HEALTHY)


@dataclass
class FitnessReport:
    """The holistic verdict on one strategy result."""

    status: str
    score: float                       # final 0-100 (after kill-switch + penalty)
    raw_score: float                   # composite before penalty / kill-switch
    grade: str
    viable: bool                       # no kill-switch tripped
    categories: dict = field(default_factory=dict)      # {name: CategoryScore.to_dict()}
    kill_switches: list = field(default_factory=list)   # [KillSwitch.to_dict()]
    penalties: dict | None = None      # PenaltyReport.to_dict() (None if no baseline)
    inputs: dict = field(default_factory=dict)          # FitnessInputs snapshot
    baseline: dict | None = None       # baseline FitnessInputs snapshot
    context: dict = field(default_factory=dict)
    reasons: list = field(default_factory=list)
    created: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def healthy(self) -> bool:
        return self.status == HEALTHY

    @property
    def non_viable(self) -> bool:
        return self.status == NON_VIABLE

    @property
    def rejected(self) -> bool:
        return self.status == REJECTED

    def tripped_switches(self) -> list:
        return [k for k in self.kill_switches if k.get("triggered")]

    def summary(self) -> dict:
        """Compact agent-tier view (no per-component granularity)."""
        return {
            "schema": "mofp/1",
            "status": self.status,
            "score": self.score,
            "raw_score": self.raw_score,
            "grade": self.grade,
            "viable": self.viable,
            "created": self.created,
            "context": self.context,
            "category_scores": {k: round(v["score"] * 100, 1)
                                for k, v in self.categories.items()},
            "tripped_switches": [k["name"] for k in self.tripped_switches()],
            "penalty": (None if self.penalties is None
                        else self.penalties.get("total_penalty")),
            "reasons": self.reasons,
            "inputs": self.inputs,
        }

    def to_dict(self) -> dict:
        d = self.summary()
        d["categories"] = self.categories
        d["kill_switches"] = self.kill_switches
        d["penalties"] = self.penalties
        d["baseline"] = self.baseline
        return d


class MOFPEngine:
    """Build with an :class:`MOFPConfig`, then :meth:`evaluate` a result."""

    def __init__(self, cfg: MOFPConfig):
        self.cfg = cfg

    # ── public API ───────────────────────────────────────────────────
    def evaluate(self, result, baseline=None, *, timeframe: str | None = None,
                 bars_per_year: float | None = None, calendar: str = "crypto",
                 label: str = "candidate", context: dict | None = None) -> FitnessReport:
        """Evaluate one backtest ``result``; optionally compare to ``baseline``.

        ``result`` / ``baseline`` may be any object exposing ``.metrics`` /
        ``.trades`` / (optionally) ``.equity`` / ``.n_bars`` — a ``BacktestResult``
        or a QSIM ``EvalResult`` both work.
        """
        inp = FitnessInputs.from_result(
            result, timeframe=timeframe, bars_per_year=bars_per_year,
            calendar=calendar, label=label)
        return self.evaluate_inputs(
            inp,
            FitnessInputs.from_result(baseline, timeframe=timeframe,
                                      bars_per_year=bars_per_year, calendar=calendar,
                                      label="baseline")
            if baseline is not None else None,
            context=context,
        )

    def evaluate_inputs(self, inp: FitnessInputs,
                        baseline: FitnessInputs | None = None,
                        context: dict | None = None) -> FitnessReport:
        """The pure-data evaluation path (no backtest objects)."""
        cfg = self.cfg

        categories = score_categories(inp, cfg)
        raw = composite_score(categories)

        switches = evaluate_kill_switches(inp, cfg)
        viable = not any_triggered(switches)

        penalties: PenaltyReport | None = None
        if baseline is not None:
            penalties = evaluate_penalties(baseline, inp, cfg)

        reasons: list[str] = []
        if not viable:
            score = 0.0
            status = NON_VIABLE
            for k in switches:
                if k.triggered:
                    reasons.append(f"KILL-SWITCH [{k.name}]: {k.reason}")
        else:
            discount = penalties.total_penalty if penalties else 0.0
            score = round(raw * (1.0 - discount), 2)
            if penalties and penalties.rejected:
                status = REJECTED
                reasons.append(
                    f"trade-off REJECTED: aggregate degradation penalty "
                    f"{penalties.total_penalty:.2f} >= {penalties.reject_threshold:.2f}")
                for pp in penalties.violations():
                    amp = " [amplified: headline improved]" if pp.amplified else ""
                    reasons.append(f"  degraded {pp.name}: {pp.note}{amp}")
            else:
                status = self._band(score, cfg)
                if penalties and penalties.violations():
                    reasons.append(
                        f"accepted with minor degradation (penalty "
                        f"{penalties.total_penalty:.2f} < {penalties.reject_threshold:.2f})")
                reasons.extend(self._category_reasons(categories))

        ctx = dict(context or {})
        ctx.setdefault("label", inp.label)

        return FitnessReport(
            status=status,
            score=score,
            raw_score=raw,
            grade=grade(score),
            viable=viable,
            categories={k: v.to_dict() for k, v in categories.items()},
            kill_switches=[k.to_dict() for k in switches],
            penalties=penalties.to_dict() if penalties else None,
            inputs=inp.to_dict(),
            baseline=baseline.to_dict() if baseline is not None else None,
            context=ctx,
            reasons=reasons,
        )

    # ── helpers ──────────────────────────────────────────────────────
    @staticmethod
    def _band(score: float, cfg: MOFPConfig) -> str:
        if score >= cfg.healthy_floor:
            return HEALTHY
        if score >= cfg.acceptable_floor:
            return ACCEPTABLE
        return WEAK

    @staticmethod
    def _category_reasons(categories: dict) -> list:
        """Surface the weakest sub-metric so the report explains the score."""
        out: list[str] = []
        for name, cat in categories.items():
            comps = cat.components
            if not comps:
                continue
            worst = min(comps.items(), key=lambda kv: kv[1]["score"])
            out.append(
                f"{name}: {cat.score*100:.0f}/100 "
                f"(weakest: {worst[0]} {worst[1]['score']*100:.0f}/100)")
        return out
