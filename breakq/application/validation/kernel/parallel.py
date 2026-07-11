"""Deterministic parallel mapping for validation tasks.

Backends: ``loky`` (joblib — robust reusable process pools on Windows),
``process`` (stdlib ProcessPoolExecutor), ``serial``.  ``auto`` picks loky
when more than one job is requested and the interpreter is not frozen
(Nuitka/PyInstaller builds fall back to serial — safe over fast).

Determinism contract: results are returned IN TASK ORDER regardless of
completion order, and every stochastic recipe's seed is fixed at plan time —
so ``n_jobs=1`` and ``n_jobs=8`` produce identical records.
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Callable, Sequence

log = logging.getLogger("breakq.validation.parallel")


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False)) or ("__compiled__" in globals())


def resolve_n_jobs(n_jobs: int) -> int:
    if n_jobs == 1:
        return 1
    cpu = os.cpu_count() or 1
    if n_jobs <= 0:
        return max(1, min(cpu - 1, 8))
    return max(1, min(n_jobs, cpu))


def resolve_backend(backend: str, n_jobs: int) -> str:
    if n_jobs <= 1:
        return "serial"
    backend = (backend or "auto").lower()
    if backend == "auto":
        if _is_frozen():
            return "serial"
        try:
            import joblib  # noqa: F401
            return "loky"
        except ImportError:
            return "process"
    if backend not in ("loky", "process", "serial"):
        raise ValueError(f"unknown parallel backend {backend!r}")
    return backend


class ParallelMap:
    """Ordered map over picklable payloads with a module-level function."""

    def __init__(self, n_jobs: int = 0, backend: str = "auto"):
        self.n_jobs = resolve_n_jobs(n_jobs)
        self.backend = resolve_backend(backend, self.n_jobs)

    def map(self, fn: Callable, payloads: Sequence) -> list:
        if not payloads:
            return []
        if self.backend == "serial" or len(payloads) == 1:
            return [fn(p) for p in payloads]
        if self.backend == "loky":
            return self._map_loky(fn, payloads)
        return self._map_process(fn, payloads)

    def _map_loky(self, fn: Callable, payloads: Sequence) -> list:
        from joblib import Parallel, delayed

        try:
            return Parallel(n_jobs=self.n_jobs, backend="loky")(
                delayed(fn)(p) for p in payloads
            )
        except Exception as exc:  # pool failure degrades to slow-but-correct
            log.warning("loky pool failed (%s); falling back to serial", exc)
            return [fn(p) for p in payloads]

    def _map_process(self, fn: Callable, payloads: Sequence) -> list:
        import concurrent.futures as cf

        try:
            with cf.ProcessPoolExecutor(max_workers=self.n_jobs) as pool:
                return list(pool.map(fn, payloads))
        except Exception as exc:
            log.warning("process pool failed (%s); falling back to serial", exc)
            return [fn(p) for p in payloads]
