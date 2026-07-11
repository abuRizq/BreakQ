"""ExecutionService — the one place validation backtests are dispatched.

Responsibilities:

- **enrich-once**: features computed one time per symbol at full history;
  windowed evaluations slice the enriched frames with leading warm context
  (each evaluation gets its own copy — the engine mutates its frames).
- **memoization**: tasks are deduplicated by canonical cache key across every
  suite in the run; a FULL-capture result serves later SUMMARY requests.
- **parallelism**: cache misses execute through :class:`ParallelMap` in task
  order (deterministic reduce); the serial path calls the same worker code
  in-process, so parallel == serial byte-for-byte.
- **effective bounds**: the config's ``backtest.start_date``/``end_date`` are
  folded into (t_min, t_max) once; every window lives inside them.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

import pandas as pd

from breakq.domain.signals import enrich
from breakq.shared.config import EngineConfig

from . import worker
from .parallel import ParallelMap
from .tasks import CAPTURE_FULL, EvalRecord, TaskSpec

log = logging.getLogger("breakq.validation.service")


class ExecutionService:
    def __init__(self, cfg: EngineConfig, data: dict[str, pd.DataFrame],
                 timeframe: str, *, calendar: str = "crypto",
                 scratch_dir: str | Path | None = None):
        if not data:
            raise ValueError("validation: empty universe")
        self.cfg = cfg
        self.timeframe = timeframe
        self.calendar = calendar
        self._scratch = Path(scratch_dir) if scratch_dir else None
        self._pmap = ParallelMap(cfg.validation.execution.n_jobs,
                                 cfg.validation.execution.backend)
        self._cache_enabled = bool(cfg.validation.execution.cache)
        self._records: dict[str, EvalRecord] = {}
        self._token: str | None = None
        self._counters = {"backtests_run": 0, "cache_hits": 0}

        self.raw = dict(data)
        self.enriched = {sym: enrich(df) for sym, df in self.raw.items()}

        # Effective evaluation bounds: data range ∩ configured date range.
        t_min = min(df.index[0] for df in self.raw.values())
        t_max = max(df.index[-1] for df in self.raw.values())
        if cfg.backtest.start_date:
            t_min = max(t_min, pd.Timestamp(cfg.backtest.start_date, tz="UTC"))
        if cfg.backtest.end_date:
            t_max = min(t_max, pd.Timestamp(cfg.backtest.end_date, tz="UTC")
                        + pd.Timedelta(days=1))
        self.t_min, self.t_max = t_min, t_max

    # ── properties ───────────────────────────────────────────────────────────
    @property
    def symbols(self) -> tuple:
        return tuple(sorted(self.raw))

    @property
    def n_jobs(self) -> int:
        return self._pmap.n_jobs

    @property
    def counters(self) -> dict:
        return dict(self._counters)

    def baseline_task(self, capture: str = CAPTURE_FULL) -> TaskSpec:
        """The canonical full-range evaluation every suite anchors on."""
        return TaskSpec(
            task_id="baseline",
            window=(str(self.t_min), str(self.t_max)),
            capture=capture,
        )

    def baseline(self) -> EvalRecord:
        return self.run([self.baseline_task()])[0]

    # ── execution ────────────────────────────────────────────────────────────
    def run(self, tasks: list[TaskSpec]) -> list[EvalRecord]:
        """Execute tasks (deduplicated, memoized, parallel); results in order."""
        want: dict[str, TaskSpec] = {}
        for t in tasks:
            key = t.cache_key()
            prev = want.get(key)
            if prev is None or (t.capture == CAPTURE_FULL
                                and prev.capture != CAPTURE_FULL):
                want[key] = t

        misses: list[TaskSpec] = []
        for key, t in want.items():
            cached = self._records.get(key) if self._cache_enabled else None
            # A cached SUMMARY cannot serve a FULL request — re-run upgraded.
            if cached is not None and not (t.capture == CAPTURE_FULL
                                           and cached.trades is None and cached.ok):
                self._counters["cache_hits"] += 1
            else:
                misses.append(t)
        if misses:
            records = self._execute(misses)
            for rec in records:
                self._records[rec.key] = rec
            self._counters["backtests_run"] += len(records)
        return [self._records[t.cache_key()] for t in tasks]

    def _execute(self, tasks: list[TaskSpec]) -> list[EvalRecord]:
        token = self._ensure_token()
        payloads = [{
            "universe_token": token,
            "cfg": self.cfg,
            "timeframe": self.timeframe,
            "calendar": self.calendar,
            "task": task,
            "context_bars": self.cfg.backtest.warmup_bars,
        } for task in tasks]
        t0 = time.perf_counter()
        records = self._pmap.map(worker.run_task, payloads)
        log.info("validation: executed %d evaluations in %.1fs (n_jobs=%d)",
                 len(records), time.perf_counter() - t0, self._pmap.n_jobs)
        return records

    def _ensure_token(self) -> str:
        """The universe token: an in-process cache key, and (for process pools)
        the path of a joblib dump the workers load once each."""
        if self._token is not None:
            return self._token
        token = f"validation-universe-{id(self)}"
        if self._pmap.backend != "serial":
            base = self._scratch or Path(self.cfg.paths.runs_dir) / "_validation_cache"
            base.mkdir(parents=True, exist_ok=True)
            import joblib

            path = base / f"{token}.joblib"
            joblib.dump(self.raw, path, compress=0)
            token = str(path)
        self._token = token
        # Serial (and the parent process generally) serves straight from memory.
        worker.seed_caches(token, self.raw, self.enriched)
        return token

    def cleanup(self) -> None:
        if self._token and self._pmap.backend != "serial":
            try:
                Path(self._token).unlink(missing_ok=True)
            except OSError:
                pass
