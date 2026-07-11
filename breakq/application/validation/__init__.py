"""Validation Stack v2 — the unified institutional validation system.

The greenfield successor (2026-07-10) to the four legacy protocols (QSIM /
MOFP / WFO-CV / Robustness Framework).  One command (``breakq validate``) runs
eight evidence *suites* over the production :class:`Backtester` — the same
pipeline live capital trades, preserving the no-lookahead invariant — and folds
them into a single deterministic verdict with full gate-level provenance:

======================  ======================================================
Suite                   Question it answers
======================  ======================================================
``significance``        Is the edge statistically distinguishable from noise?
                        (PSR / DSR with HAC-adjusted SE, minTRL, trade-level
                        stationary-bootstrap tests)
``temporal``            Does it generalize forward through unseen time?
                        (purged+embargoed walk-forward, paired fold statistics,
                        regime-conditional breakdown)
``overfit``             Is it selection bias or path luck?  (canonical CPCV,
                        Monte-Carlo permutation tests, random-entry nulls;
                        PBO / Reality Check / SPA in grid mode)
``parameter``           Plateau or lucky needle?  (Sobol sampling, plateau
                        ratio, response surfaces)
``asset``               One lucky market?  (leave-k-out, HHI, contribution CIs)
``execution``           Does it survive real frictions and size?  (friction
                        multiplier sweep, TCA capacity curve)
``data``                Does it survive imperfect data?  (noise infusion, bar
                        drops, symbol outage)
``fitness``             Is it holistically healthy?  (balanced scoring,
                        kill-switches, baseline trade-off veto)
======================  ======================================================

Final verdicts: ``CERTIFIED`` / ``APPROVED`` / ``PROVISIONAL`` / ``REJECTED`` /
``VETOED`` / ``INCONCLUSIVE``.  Configuration lives in the ``validation:``
section (:class:`breakq.shared.config.ValidationConfig`); effort levels
(``quick`` / ``standard`` / ``deep``) scale sampling budgets only, never the
statistical bases.

Layout:

- ``kernel/``  — the execution engine: enrich-once frame cache, memoized
  evaluations, Windows-safe deterministic parallelism, seeded data transforms,
  purged/embargoed window construction, the random-entry null.
- ``stats/``   — the statistics library (scipy/statsmodels-backed): Sharpe
  inference, block bootstraps, multiple-testing corrections, CSCV-PBO,
  permutation machinery, regime labelling.
- ``suites/``  — the eight evidence suites (plan tasks -> evaluate records).
- ``verdict``  — the unified verdict fold.
- ``report/``  — machine / agent / human artifact writers + the tearsheet.

scipy / statsmodels / joblib are imported lazily inside this package so that
non-validation CLI paths never pay for them (Nuitka packaging stays lean).
"""
from .runner import (  # noqa: F401
    SUITE_REGISTRY,
    ValidationError,
    build_fitness_baseline,
    run_validation,
)

__all__ = ["run_validation", "build_fitness_baseline", "ValidationError",
           "SUITE_REGISTRY"]
