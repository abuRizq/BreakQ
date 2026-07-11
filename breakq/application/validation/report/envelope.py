"""The ``breakq.agent/2`` JSON envelope — the machine contract of
``breakq validate --json``.

One JSON document on stdout.  Everything an optimizer loop needs is top-level:
the verdict + score, per-suite gates/metrics, flattened ``failures[]`` /
``warnings[]``, typed directional ``suggestions[]``, the n_trials provenance
and the execution budget.  Errors use the same schema with
``verdict: "ERROR"`` and ``exit_code: 4``.
"""
from __future__ import annotations

from .model import ValidationReport

SCHEMA = "breakq.agent/2"


def build_envelope(command: str, report: ValidationReport, *,
                   workspace: str | None = None,
                   artifacts: dict | None = None) -> dict:
    summary = report.summary()
    payload = {
        "schema": SCHEMA,
        "command": command,
        "mode": report.mode,
        "verdict": report.final_verdict,
        "score": report.score,
        "passed": report.passed,
        "exit_code": report.exit_code,
        "level": report.level,
        "suites": summary["suites"],
        "failures": summary["failures"],
        "warnings": summary["warnings"],
        "kill_switches": summary["kill_switches"],
        "suggestions": summary["suggestions"],
        "caps_applied": summary["caps_applied"],
        "n_trials": summary["n_trials"],
        "budget": summary["budget"],
        "baseline": summary["baseline"],
    }
    if report.candidates is not None:
        payload["candidates"] = report.candidates
        payload["best"] = report.candidates[0] if report.candidates else None
    if report.search is not None:
        payload["search"] = report.search
    if workspace:
        payload["workspace"] = str(workspace)
    if artifacts:
        payload["artifacts"] = artifacts
    return payload


def build_error_envelope(command: str, message: str) -> dict:
    return {
        "schema": SCHEMA,
        "command": command,
        "mode": "single",
        "verdict": "ERROR",
        "score": 0.0,
        "passed": False,
        "exit_code": 4,
        "error": message,
    }
