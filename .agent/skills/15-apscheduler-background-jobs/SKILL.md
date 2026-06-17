---
name: apscheduler-background-jobs
description: "Scheduled background jobs with APScheduler (AsyncIOScheduler) — interval & cron triggers, no-overlap execution, dependency injection via a composition root, persistent SQLAlchemy job store, graceful FastAPI-lifespan start/stop. The Quartz.NET equivalent."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: APScheduler, SQLAlchemy
---

# Background Jobs (Python / APScheduler)

## Overview

APScheduler is the Pythonic Quartz.NET: schedule callables by interval or cron, persist schedules, prevent overlap, run inside the app's event loop. For heavier distributed workloads use **Celery/Arq**; for in-process scheduled jobs (outbox poller, cleanups, periodic syncs) APScheduler is the right fit.

| Quartz.NET | APScheduler |
|------------|-------------|
| `IJob.Execute` | a plain `async def` (or sync) callable |
| `[DisallowConcurrentExecution]` | `max_instances=1` (+ `coalesce=True`) |
| `SimpleScheduleBuilder` (interval) | `trigger="interval", seconds=...` |
| `CronScheduleBuilder` | `trigger="cron", hour=..., minute=...` |
| persistent job store | `SQLAlchemyJobStore(url=...)` |
| `AddQuartzHostedService` | start/stop in the FastAPI lifespan |
| DI into jobs | bind deps via a closure/composition root |
| clustering | run one scheduler instance, or `with_for_update(skip_locked)` in the job |

---

## Scheduler setup

```python
# src/<package>/infrastructure/scheduler/scheduler.py
from __future__ import annotations

from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler


def build_scheduler(db_url: str) -> AsyncIOScheduler:
    return AsyncIOScheduler(
        jobstores={"default": SQLAlchemyJobStore(url=db_url)},  # schedules survive restarts
        executors={"default": AsyncIOExecutor()},
        job_defaults={
            "coalesce": True,       # collapse missed runs into one (don't stampede after downtime)
            "max_instances": 1,     # ≈ [DisallowConcurrentExecution]
            "misfire_grace_time": 30,
        },
        timezone="UTC",
    )
```

---

## Jobs (DI via closures)

APScheduler stores a reference to a callable, so inject dependencies by binding a thin wrapper that opens a fresh request scope per run:

```python
# src/<package>/infrastructure/scheduler/jobs.py
import structlog

log = structlog.get_logger("jobs")


def make_jobs(container):
    """Return named coroutines that open a fresh scoped session per execution
    (jobs are singletons; per-run scope mirrors a web request)."""

    async def process_outbox_cycle() -> None:
        async with container.session_scope() as session:           # fresh AsyncSession
            from ..outbox.processor import process_outbox
            await process_outbox(session, container.mediator())

    async def process_pending_orders() -> None:
        log.info("pending_orders_started")
        async with container.session_scope() as session:
            orders = container.orders(session)
            for order in await orders.list_pending():
                await container.order_processor().process(order)

    async def cleanup_processed_outbox() -> None:
        async with container.session_scope() as session:
            await session.execute(text(
                "DELETE FROM outbox_message "
                "WHERE processed_on_utc < now() - interval '7 days'"))
            await session.commit()

    return {
        "process_outbox": process_outbox_cycle,
        "process_pending_orders": process_pending_orders,
        "cleanup_outbox": cleanup_processed_outbox,
    }
```

---

## Registering schedules

```python
# src/<package>/infrastructure/scheduler/configure.py
def register_jobs(scheduler, jobs: dict) -> None:
    # interval (the SimpleSchedule equivalent)
    scheduler.add_job(jobs["process_outbox"], "interval", seconds=10,
                      id="process_outbox", replace_existing=True)

    scheduler.add_job(jobs["process_pending_orders"], "interval", minutes=5,
                      id="process_pending_orders", replace_existing=True)

    # cron (the CronSchedule equivalent) — daily 02:30 UTC
    scheduler.add_job(jobs["cleanup_outbox"], "cron", hour=2, minute=30,
                      id="cleanup_outbox", replace_existing=True)
```

`id=` + `replace_existing=True` make registration idempotent across restarts (so a persistent job store doesn't accumulate duplicates).

---

## Lifespan integration (the hosted-service equivalent)

```python
# src/<package>/api/main.py
from contextlib import asynccontextmanager

from fastapi import FastAPI

from ..infrastructure.scheduler.configure import register_jobs
from ..infrastructure.scheduler.jobs import make_jobs
from ..infrastructure.scheduler.scheduler import build_scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler = build_scheduler(settings.scheduler_db_url)
    register_jobs(scheduler, make_jobs(container))
    scheduler.start()
    app.state.scheduler = scheduler
    try:
        yield
    finally:
        scheduler.shutdown(wait=True)        # graceful: let running jobs finish
```

---

## Settings

```python
class SchedulerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SCHEDULER_")
    enabled: bool = True
    db_url: str                              # persistent job store
    outbox_interval_seconds: int = 10
```

---

## Distributed considerations

- **Single scheduler instance** is simplest: run the scheduler in one replica (or a dedicated worker), not in every API pod, to avoid duplicate runs.
- If every pod runs the scheduler, make the *job body* safe — e.g. the outbox processor's `with_for_update(skip_locked=True)` lets many workers cooperate without double-processing.
- For true distributed scheduling/heavy fan-out, use **Celery beat** or **Arq** instead.

---

## Critical Rules

1. **`AsyncIOScheduler`** for async apps — runs jobs on the app's event loop.
2. **`max_instances=1` (+ `coalesce`)** to prevent overlapping runs (the `[DisallowConcurrentExecution]` analog).
3. **Open a fresh session/scope per run** — don't share a request session with a job.
4. **Stable `id=` + `replace_existing=True`** for idempotent registration.
5. **Persistent `SQLAlchemyJobStore`** so schedules survive restarts.
6. **Start/stop in the lifespan**; `shutdown(wait=True)` for graceful drain.
7. **Catch & log inside jobs** — an unhandled exception shouldn't kill the schedule.
8. **One scheduler instance** (or make job bodies concurrency-safe).
9. **UTC everywhere** for triggers.
10. **Heavy/distributed work → Celery/Arq**, not APScheduler.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: blocking the event loop in an async job
async def sync_report():
    return heavy_cpu_thing()          # blocks all other jobs + requests
# ✅ CORRECT: offload
async def sync_report():
    return await asyncio.to_thread(heavy_cpu_thing)

# ❌ WRONG: scheduler in every API replica → N× duplicate runs
# ✅ CORRECT: one scheduler replica, OR skip_locked in the job body

# ❌ WRONG: reusing a request-scoped session inside a job
scheduler.add_job(lambda: process(request_session))
# ✅ CORRECT: open a fresh scope per run
async def job(): 
    async with container.session_scope() as s: await process(s)
```

---

## Related Skills

- `14-outbox-pattern` — the outbox poller this schedules
- `25-options-pattern` — `SchedulerSettings`
- `24-logging-configuration` — job logging
- `06-sqlalchemy-configuration` — the job-store database
