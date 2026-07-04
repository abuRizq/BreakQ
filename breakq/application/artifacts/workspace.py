"""Run-scoped artifact workspace — the *Separation of Consumption Concerns* router.

The legacy engine dumped every artifact (trades CSV, equity CSV, ledger JSONL,
analysis Markdown) flat into ``output/`` keyed only by a timestamp in the
filename.  Hundreds of files accumulated in one directory: humans drowned in
noise, agents could not load a run without globbing, and nothing was laid out
for an ML pipeline.

This module replaces that with a strict, run-centric tree.  Every run gets one
self-contained directory under ``runs/<run_id>/`` with three consumer-segregated
tiers — each one engineered for exactly one reader:

    machine/   Immutable, granular data for ML / feature-engineering pipelines
               (raw CSV + the full per-run JSONL ledger).  No human or agent is
               expected to read these by eye.
    agent/     A single compressed ``summary.json`` — aggregated telemetry sized
               to drop into an LLM context window without noise.
    human/     Narrative ``report.md`` + a dependency-free ``dashboard.html``
               (inline SVG) for a portfolio manager's executive review.

A ``manifest.json`` at the run root ties the tiers together and records the
run's identity (engine version, config snapshot, universe, period, schema
versions, artifact map).  An append-only ``runs/index.jsonl`` plus a
``runs/latest.json`` pointer make runs discoverable in O(1) without scanning
the tree — the precise failure mode this architecture retires.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

MANIFEST_SCHEMA_VERSION = 1
RUN_ID_FORMAT = "%Y%m%dT%H%M%SZ"


def new_run_id(now: datetime | None = None) -> str:
    """A UTC second-resolution run identifier, e.g. ``20260613T145822Z``."""
    now = now or datetime.now(timezone.utc)
    return now.strftime(RUN_ID_FORMAT)


@dataclass
class RunWorkspace:
    """Owns the on-disk layout for a single run.

    The tier directories are created eagerly on construction so that streaming
    writers (the ledger) can target ``machine/`` while the run is still in
    progress.  Collisions on the second-resolution ``run_id`` are resolved with
    a numeric suffix so rapid scripted runs never clobber one another.
    """

    MACHINE = "machine"
    AGENT = "agent"
    HUMAN = "human"
    TIERS = (MACHINE, AGENT, HUMAN)

    runs_dir: Path
    mode: str = "backtest"
    run_id: str = field(default_factory=new_run_id)
    root: Path = field(init=False)

    def __init__(self, runs_dir: str | Path, mode: str = "backtest",
                 run_id: str | None = None):
        self.runs_dir = Path(runs_dir)
        self.mode = mode
        self.run_id = run_id or new_run_id()
        self.root = self._unique_root(self.run_id)
        self.run_id = self.root.name
        for tier in self.TIERS:
            (self.root / tier).mkdir(parents=True, exist_ok=True)
        log.debug("run workspace created at %s", self.root)

    def _unique_root(self, run_id: str) -> Path:
        # Atomically CLAIM the directory (mkdir with exist_ok=False) instead of
        # check-then-create: two runs started in the same second would otherwise
        # both see the candidate as free and mix their artifacts in one dir.
        candidates = (self.runs_dir / run_id,
                      *(self.runs_dir / f"{run_id}-{n}" for n in range(1, 1000)))
        for candidate in candidates:
            try:
                candidate.mkdir(parents=True, exist_ok=False)
                return candidate
            except FileExistsError:
                continue
        raise RuntimeError(f"could not allocate a unique run dir for {run_id}")

    # ── tier paths ────────────────────────────────────────────────

    def tier_dir(self, tier: str) -> Path:
        if tier not in self.TIERS:
            raise ValueError(f"unknown tier {tier!r}; expected one of {self.TIERS}")
        return self.root / tier

    def path(self, tier: str, name: str) -> Path:
        return self.tier_dir(tier) / name

    def machine(self, name: str) -> Path:
        return self.path(self.MACHINE, name)

    def agent(self, name: str) -> Path:
        return self.path(self.AGENT, name)

    def human(self, name: str) -> Path:
        return self.path(self.HUMAN, name)

    def relpath(self, p: str | Path) -> str:
        """POSIX-style path relative to the run root, for the manifest map."""
        return Path(p).resolve().relative_to(self.root.resolve()).as_posix()

    # ── manifest + discovery index ────────────────────────────────

    @property
    def manifest_path(self) -> Path:
        return self.root / "manifest.json"

    def write_manifest(self, manifest: dict) -> Path:
        manifest = {"schema_version": MANIFEST_SCHEMA_VERSION, **manifest}
        self.manifest_path.write_text(
            json.dumps(manifest, indent=2, default=str), encoding="utf-8"
        )
        return self.manifest_path

    def register(self, index_row: dict) -> None:
        """Append a one-line summary to ``runs/index.jsonl`` and update
        ``runs/latest.json`` so the newest run is discoverable in O(1)."""
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        row = {"run_id": self.run_id, "mode": self.mode,
               "path": self.root.relative_to(self.runs_dir).as_posix(), **index_row}
        index = self.runs_dir / "index.jsonl"
        with open(index, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, default=str) + "\n")
        (self.runs_dir / "latest.json").write_text(
            json.dumps(row, indent=2, default=str), encoding="utf-8"
        )

    # ── discovery (read side) ─────────────────────────────────────

    @classmethod
    def find_runs(cls, runs_dir: str | Path) -> list[Path]:
        """Run directories (those with a manifest), newest first by mtime."""
        runs_dir = Path(runs_dir)
        if not runs_dir.exists():
            return []
        runs = [p.parent for p in runs_dir.glob("*/manifest.json")]
        runs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return runs

    @classmethod
    def latest_run(cls, runs_dir: str | Path) -> Path | None:
        runs = cls.find_runs(runs_dir)
        return runs[0] if runs else None
