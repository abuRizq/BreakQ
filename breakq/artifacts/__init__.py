"""Artifact routing — *Separation of Consumption Concerns*.

Every run is materialized into ``runs/<run_id>/`` with three consumer tiers:

    machine/   raw CSV + per-run JSONL ledger          → ML / data pipelines
    agent/     compact ``summary.json``                 → LLM context window
    human/     ``report.md`` + ``dashboard.html``       → portfolio manager

See ``workspace.RunWorkspace`` for the layout and discovery index, and
``finalize.finalize_backtest`` for the one-call writer used by the CLI.
"""
from .dashboard import build_dashboard_html
from .finalize import finalize_backtest
from .summary import build_agent_summary
from .workspace import MANIFEST_SCHEMA_VERSION, RunWorkspace, new_run_id

__all__ = [
    "RunWorkspace",
    "new_run_id",
    "MANIFEST_SCHEMA_VERSION",
    "finalize_backtest",
    "build_agent_summary",
    "build_dashboard_html",
]
