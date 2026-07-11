"""Run-workspace writer for validation runs (mode="validation")."""
from __future__ import annotations

import json
from pathlib import Path

from .markdown import render_markdown
from .model import ValidationReport


def write_workspace(report: ValidationReport, runs_dir: str | Path) -> dict:
    from breakq.application.artifacts import RunWorkspace

    ws = RunWorkspace(runs_dir, mode="validation")
    machine = ws.machine("validation.json")
    machine.write_text(json.dumps(report.to_dict(), indent=2, default=str),
                       encoding="utf-8")
    agent = ws.agent("validation_summary.json")
    agent.write_text(json.dumps(report.summary(), indent=2, default=str),
                     encoding="utf-8")
    human = ws.human("validation_report.md")
    human.write_text(render_markdown(report), encoding="utf-8")

    artifacts = {
        "machine": {"validation": ws.relpath(machine)},
        "agent": {"summary": ws.relpath(agent)},
        "human": {"report": ws.relpath(human)},
    }
    from .tearsheet import build_tearsheet_html

    ts_path = ws.human("tearsheet.html")
    ts_path.write_text(build_tearsheet_html(report), encoding="utf-8")
    artifacts["human"]["tearsheet"] = ws.relpath(ts_path)

    ws.write_manifest({
        "mode": "validation",
        "run_id": ws.run_id,
        "created": report.created,
        "final_verdict": report.final_verdict,
        "score": report.score,
        "level": report.level,
        "verdicts": {s.suite: s.verdict for s in report.suites},
        "context": report.context,
        "artifacts": artifacts,
    })
    ws.register({"verdict": report.final_verdict, "score": report.score})
    return {"root": str(ws.root), "artifacts": artifacts, "run_id": ws.run_id}
