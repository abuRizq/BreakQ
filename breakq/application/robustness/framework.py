"""The unified Robustness Framework — the facade that folds the three isolated
validation protocols into one board-ready verdict.

Each protocol answers a different question about the *same* production strategy:

    QSIM   (Structural Immunity)   — "is the edge real, or curve-fit luck?"
    MOFP   (Health Supervisor)     — "is the strategy holistically viable, or did
                                      we sacrifice a pillar to chase a metric?"
    WFO-CV (Temporal Isolation)    — "does the edge survive unseen time, or was it
                                      a property of one path through history?"

In isolation each is a separate command, a separate verdict vocabulary and a
separate run-workspace.  :class:`RobustnessFramework` runs them over one loaded
universe, maps each protocol's native verdict onto the shared kernel gate
(:data:`~breakq.application.robustness.result.PASS` / ``WARN`` / ``FAIL`` /
``SKIP``), and folds the gates into a single deterministic 6-level verdict with a
strict "worst-gate is a hard ceiling" rule and a composite robustness index:

    CERTIFIED     every gate PASSed and the composite index is exceptional.
    ROBUST        every gate PASSed.
    CONDITIONAL   no gate FAILed, but at least one WARNed — deploy with caveats.
    FRAGILE       at least one gate FAILed — illusory / curve-fit / path-bound.
    NON_VIABLE    a MOFP hard kill-switch tripped (ruin / toxic concentration) —
                  an absolute floor that overrides everything else.
    INCONCLUSIVE  every selected protocol was skipped / not evaluable.

The framework is a pure application orchestrator: it depends only on the three
protocol packages (which depend on the robustness kernel) and the shared config.
The protocols are imported lazily inside :meth:`run` so importing this module —
and thus the ``robustness`` package — never triggers a protocol import cycle.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from breakq.shared.config import EngineConfig

from .result import FAIL, PASS, SKIP, WARN, worst_verdict

log = logging.getLogger(__name__)

# ── unified verdict vocabulary (best -> worst) ──────────────────────────────
CERTIFIED = "CERTIFIED"
ROBUST = "ROBUST"
CONDITIONAL = "CONDITIONAL"
FRAGILE = "FRAGILE"
NON_VIABLE = "NON_VIABLE"
INCONCLUSIVE = "INCONCLUSIVE"

FINAL_VERDICTS = (CERTIFIED, ROBUST, CONDITIONAL, FRAGILE, NON_VIABLE, INCONCLUSIVE)

# A unified verdict that clears the bar for (paper) deployment.
_DEPLOYABLE = (CERTIFIED, ROBUST, CONDITIONAL)

# Default protocol selection (also overridable per-run / via config).
PROTOCOLS = ("qsim", "mofp", "wfocv")

_PROTOCOL_NAMES = {
    "qsim": "QSIM — Structural Immunity",
    "mofp": "MOFP — Health Supervisor",
    "wfocv": "WFO-CV — Temporal Isolation",
}


@dataclass
class GateResult:
    """One protocol's contribution to the unified verdict.

    ``gate`` is the protocol's native verdict mapped onto the shared kernel
    vocabulary; ``score`` is its robustness sub-score normalized to 0-100.
    """

    key: str                 # "qsim" / "mofp" / "wfocv"
    protocol: str            # human name
    native_verdict: str      # the protocol's own verdict (e.g. "IMMUNE")
    gate: str                # PASS / WARN / FAIL / SKIP
    score: float             # 0-100 sub-score
    headline: str            # one-line summary

    @property
    def skipped(self) -> bool:
        return self.gate == SKIP

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "protocol": self.protocol,
            "native_verdict": self.native_verdict,
            "gate": self.gate,
            "score": round(float(self.score), 2),
            "headline": self.headline,
        }


@dataclass
class RobustnessReport:
    """The single, folded verdict over QSIM + MOFP + WFO-CV."""

    final_verdict: str               # CERTIFIED / ROBUST / CONDITIONAL / FRAGILE / NON_VIABLE / INCONCLUSIVE
    robustness_index: float          # composite 0-100 over the non-skipped gates
    gates: list                      # list[GateResult]
    qsim: object = None              # QSIMReport | None
    mofp: object = None              # FitnessReport | None
    wfocv: object = None             # WFOCVReport | None
    context: dict = field(default_factory=dict)
    reasons: list = field(default_factory=list)
    elapsed_s: float = 0.0
    created: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    # ── verdict predicates ───────────────────────────────────────────
    @property
    def certified(self) -> bool:
        return self.final_verdict == CERTIFIED

    @property
    def deployable(self) -> bool:
        return self.final_verdict in _DEPLOYABLE

    @property
    def fragile(self) -> bool:
        return self.final_verdict == FRAGILE

    @property
    def non_viable(self) -> bool:
        return self.final_verdict == NON_VIABLE

    def gate_by_key(self) -> dict:
        return {g.key: g for g in self.gates}

    # ── serialization (mirrors the protocol reports' two-tier shape) ──
    def summary(self) -> dict:
        """Compact agent-tier view — folded verdict + each protocol's own summary."""
        return {
            "schema": "robustness/1",
            "final_verdict": self.final_verdict,
            "robustness_index": self.robustness_index,
            "created": self.created,
            "elapsed_s": round(self.elapsed_s, 2),
            "context": self.context,
            "gates": [g.to_dict() for g in self.gates],
            "reasons": self.reasons,
            "protocols": {
                "qsim": self.qsim.summary() if self.qsim is not None else None,
                "mofp": self.mofp.summary() if self.mofp is not None else None,
                "wfocv": self.wfocv.summary() if self.wfocv is not None else None,
            },
        }

    def to_dict(self) -> dict:
        """Full machine-tier view — embeds every protocol's granular ``to_dict``."""
        d = self.summary()
        d["protocols"] = {
            "qsim": self.qsim.to_dict() if self.qsim is not None else None,
            "mofp": self.mofp.to_dict() if self.mofp is not None else None,
            "wfocv": self.wfocv.to_dict() if self.wfocv is not None else None,
        }
        return d


# ── protocol verdict -> shared gate mappers ─────────────────────────────────
# Each returns a GateResult.  The protocol verdict-constants are imported lazily
# so this module never forces a protocol import (cycle-safe).

def _gate_from_qsim(rep) -> GateResult:
    from ..qsim.matrix import CONDITIONAL as Q_COND, FRAGILE as Q_FRAG, IMMUNE, INCONCLUSIVE as Q_INC
    gate = {IMMUNE: PASS, Q_COND: WARN, Q_FRAG: FAIL, Q_INC: SKIP}.get(rep.overall, SKIP)
    b = rep.baseline or {}
    headline = (f"{b.get('n_trades', 0)} trades, immunity {rep.score:.2f} "
                f"across {len(rep.engines)} engines")
    return GateResult("qsim", _PROTOCOL_NAMES["qsim"], rep.overall, gate,
                      round(float(rep.score) * 100.0, 2), headline)


def _gate_from_mofp(rep) -> GateResult:
    from ..mofp.engine import ACCEPTABLE, HEALTHY, NON_VIABLE as M_NV, REJECTED, WEAK as M_WEAK
    gate = {HEALTHY: PASS, ACCEPTABLE: PASS, M_WEAK: WARN,
            REJECTED: FAIL, M_NV: FAIL}.get(rep.status, SKIP)
    headline = f"fitness {rep.score:.0f}/100 (grade {rep.grade}), {rep.status.lower()}"
    return GateResult("mofp", _PROTOCOL_NAMES["mofp"], rep.status, gate,
                      round(float(rep.score), 2), headline)


def _gate_from_wfocv(rep) -> GateResult:
    from ..wfocv.result import (
        DEPLOYABLE, INCONCLUSIVE as W_INC, INSTITUTIONAL, OVERFIT,
        ROBUST as W_ROBUST, WEAK as W_WEAK,
    )
    gate = {INSTITUTIONAL: PASS, W_ROBUST: PASS, DEPLOYABLE: PASS,
            W_WEAK: WARN, OVERFIT: FAIL, W_INC: SKIP}.get(rep.final_verdict, SKIP)
    headline = (f"{rep.final_verdict.replace('_', ' ').lower()}, "
                f"robustness index {rep.robustness_index:.0f}/100")
    return GateResult("wfocv", _PROTOCOL_NAMES["wfocv"], rep.final_verdict, gate,
                      round(float(rep.robustness_index), 2), headline)


class RobustnessFramework:
    """Run the three validation protocols over one universe and fold the result.

    Build with the engine config + an already-loaded ``data`` universe (symbol ->
    OHLCV ``DataFrame``), then :meth:`run`.  The caller (the CLI composition root)
    is responsible for fetching enough history to honor WFO-CV's calendar windows
    and for applying any ``--quick`` budget reductions to ``cfg`` beforehand —
    exactly as the standalone ``qsim`` / ``wfocv`` commands do.
    """

    def __init__(self, cfg: EngineConfig, data: dict,
                 timeframe: str | None = None, calendar: str = "crypto"):
        if not data:
            raise ValueError("RobustnessFramework requires at least one symbol of data")
        self.cfg = cfg
        self.data = data
        self.timeframe = timeframe or cfg.scan.timeframe
        self.calendar = calendar

    def run(self, protocols=None, progress=None) -> RobustnessReport:
        """Run the selected protocols and fold them into one verdict.

        Args:
            protocols: iterable subset of ``("qsim", "mofp", "wfocv")``; ``None``
                uses the configured ``robustness.protocols`` (intersected with the
                per-protocol ``enabled`` flags).
            progress:  optional ``callable(stage: str)`` for UI feedback.
        """
        t0 = time.time()
        selected = self._select(protocols)

        def tick(stage: str):
            log.info("robustness: %s", stage)
            if progress:
                progress(stage)

        qsim_rep = mofp_rep = wfocv_rep = None
        gates: list = []

        if "qsim" in selected:
            tick("QSIM — structural immunity matrix")
            qsim_rep = self._run_qsim(tick)
            if qsim_rep is not None:
                gates.append(_gate_from_qsim(qsim_rep))

        if "mofp" in selected:
            tick("MOFP — multi-objective fitness & health")
            mofp_rep = self._run_mofp()
            if mofp_rep is not None:
                gates.append(_gate_from_mofp(mofp_rep))

        if "wfocv" in selected:
            tick("WFO-CV — temporal isolation & cross-validation")
            wfocv_rep = self._run_wfocv(tick)
            if wfocv_rep is not None:
                gates.append(_gate_from_wfocv(wfocv_rep))

        return self._fold(gates, qsim_rep, mofp_rep, wfocv_rep, t0)

    # ── protocol drivers (lazy imports keep the package import light) ──
    def _run_qsim(self, tick):
        from ..qsim import QSIMHarness, QSIMMatrix
        try:
            harness = QSIMHarness(self.cfg, self.data, timeframe=self.timeframe,
                                  calendar=self.calendar)
            return QSIMMatrix(harness, self.cfg).run(
                progress=lambda s: tick(f"qsim: {s}"))
        except Exception as exc:  # a protocol failure must not sink the whole run
            log.warning("robustness: QSIM failed (%s); recording SKIP", exc)
            return None

    def _run_mofp(self):
        from ..qsim import QSIMHarness
        from ..mofp import MOFPEngine
        try:
            # MOFP needs a single full-universe / full-period backtest result; the
            # QSIM harness produces exactly that decoupled EvalResult view.
            harness = QSIMHarness(self.cfg, self.data, timeframe=self.timeframe,
                                  calendar=self.calendar)
            result = harness.evaluate(label="candidate")
            ctx = {
                "symbols": list(self.data.keys()),
                "timeframe": self.timeframe,
                "strategies": sorted(k for k, v in self.cfg.strategies.items()
                                     if (v or {}).get("enabled", True)),
            }
            return MOFPEngine(self.cfg.mofp).evaluate(
                result, timeframe=self.timeframe, calendar=self.calendar,
                label="candidate", context=ctx)
        except Exception as exc:
            log.warning("robustness: MOFP failed (%s); recording SKIP", exc)
            return None

    def _run_wfocv(self, tick):
        from ..wfocv import WFOCVHarness, WFOCVProtocol
        try:
            harness = WFOCVHarness(self.cfg, self.data, timeframe=self.timeframe,
                                   calendar=self.calendar)
            return WFOCVProtocol(harness, self.cfg).run(
                progress=lambda s: tick(f"wfocv: {s}"))
        except Exception as exc:
            log.warning("robustness: WFO-CV failed (%s); recording SKIP", exc)
            return None

    # ── selection + fold ──────────────────────────────────────────────
    def _select(self, protocols) -> set:
        rc = getattr(self.cfg, "robustness", None)
        configured = tuple(getattr(rc, "protocols", PROTOCOLS)) if rc else PROTOCOLS
        wanted = set(protocols) if protocols is not None else set(configured)
        # honor the per-protocol enabled flag (the standalone commands force-enable
        # on demand; here we respect config but never silently run a disabled one).
        enabled = {
            "qsim": self.cfg.qsim.enabled,
            "mofp": self.cfg.mofp.enabled,
            "wfocv": self.cfg.wfocv.enabled,
        }
        return {p for p in wanted if p in PROTOCOLS and enabled.get(p, False)}

    def _weights(self) -> dict:
        rc = getattr(self.cfg, "robustness", None)
        w = getattr(rc, "weights", None)
        if w is None:
            return {"qsim": 0.34, "mofp": 0.33, "wfocv": 0.33}
        return {"qsim": float(w.qsim), "mofp": float(w.mofp), "wfocv": float(w.wfocv)}

    def _composite_index(self, gates: list) -> float:
        """Weighted mean of the non-skipped gate sub-scores (renormalized)."""
        weights = self._weights()
        num = den = 0.0
        for g in gates:
            if g.gate == SKIP:
                continue
            wt = weights.get(g.key, 0.0)
            num += wt * float(g.score)
            den += wt
        return round(num / den, 2) if den > 0 else 0.0

    def _fold(self, gates, qsim_rep, mofp_rep, wfocv_rep, t0: float) -> RobustnessReport:
        rc = getattr(self.cfg, "robustness", None)
        certified_floor = float(getattr(rc, "certified_floor", 80.0)) if rc else 80.0

        index = self._composite_index(gates)
        real = [g for g in gates if g.gate != SKIP]
        worst = worst_verdict([g.gate for g in gates]) if gates else SKIP

        reasons: list = []
        # Hard floor: a MOFP kill-switch (ruin / toxic concentration) is absolute.
        if mofp_rep is not None and getattr(mofp_rep, "non_viable", False):
            final = NON_VIABLE
            reasons.append("MOFP kill-switch tripped — operationally non-viable "
                           "regardless of the other gates.")
        elif not real:
            final = INCONCLUSIVE
            reasons.append("no protocol produced an evaluable verdict.")
        elif worst == FAIL:
            final = FRAGILE
            reasons.append("at least one protocol FAILed — the edge is illusory, "
                           "curve-fit, or path-bound. Do not deploy.")
        elif worst == WARN:
            final = CONDITIONAL
            reasons.append("no protocol FAILed but at least one WARNed — deployable "
                           "with caveats; resolve the flagged gate before scaling.")
        else:  # every non-skipped gate PASSed
            if index >= certified_floor:
                final = CERTIFIED
                reasons.append(f"every gate PASSed at an exceptional composite index "
                               f"({index:.0f} >= {certified_floor:.0f}).")
            else:
                final = ROBUST
                reasons.append(f"every gate PASSed (composite index {index:.0f}).")

        for g in gates:
            reasons.append(f"{g.protocol}: {g.native_verdict} -> {g.gate} "
                           f"(score {g.score:.0f}) — {g.headline}")

        ctx = {
            "symbols": list(self.data.keys()),
            "timeframe": self.timeframe,
            "n_symbols": len(self.data),
            "strategies": sorted(k for k, v in self.cfg.strategies.items()
                                 if (v or {}).get("enabled", True)),
            "protocols_run": [g.key for g in gates],
        }
        return RobustnessReport(
            final_verdict=final,
            robustness_index=index,
            gates=gates,
            qsim=qsim_rep,
            mofp=mofp_rep,
            wfocv=wfocv_rep,
            context=ctx,
            reasons=reasons,
            elapsed_s=time.time() - t0,
        )
