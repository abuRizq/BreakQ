---
name: health-checks
description: "Liveness/readiness health checks for FastAPI — a small async check registry, DB/Redis/external-HTTP/custom checks with tags, aggregate status, and /health, /health/live, /health/ready endpoints for Kubernetes probes."
version: 2.0.0
language: Python
framework: Python 3.11+ / FastAPI
dependencies: FastAPI, SQLAlchemy, httpx
---

# Health Checks (Python / FastAPI)

## Overview

- **Liveness** (`/health/live`) — is the process up? (no dependencies).
- **Readiness** (`/health/ready`) — can it serve traffic? (DB, cache, critical deps).
- **Full** (`/health`) — everything, for dashboards.

ASP.NET ships `AddHealthChecks().AddNpgSql(...)`. Python has no single standard, so this is a tiny, dependency-light registry (`asyncio.gather` over async checks). Status mirrors .NET: `HEALTHY` / `DEGRADED` / `UNHEALTHY`.

| .NET | Python |
|------|--------|
| `AddNpgSql(...)` | a check running `SELECT 1` via the SQLAlchemy engine |
| `AddUrlGroup(uri)` | a check doing `httpx.AsyncClient().get(url)` |
| `AddRedis(...)` | `redis.asyncio.Redis().ping()` |
| `AddCheck<T>` | any `async () -> CheckResult` |
| tags `"ready"` | a `tags` set per check; readiness filters on it |
| `UIResponseWriter` | a JSON serializer over the aggregate report |

---

## The registry

```python
# src/<package>/infrastructure/health/registry.py
from __future__ import annotations

import asyncio
import enum
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field


class Status(enum.IntEnum):
    HEALTHY = 0
    DEGRADED = 1
    UNHEALTHY = 2


@dataclass(frozen=True, slots=True)
class CheckResult:
    status: Status
    description: str = ""
    data: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    fn: Callable[[], Awaitable[CheckResult]]
    tags: frozenset[str] = frozenset()


class HealthRegistry:
    def __init__(self) -> None:
        self._checks: list[Check] = []

    def add(self, name: str, fn, *, tags: set[str] | None = None) -> None:
        self._checks.append(Check(name, fn, frozenset(tags or set())))

    async def run(self, *, only_tag: str | None = None) -> dict:
        checks = [c for c in self._checks if only_tag is None or only_tag in c.tags]

        async def _run(c: Check) -> tuple[str, CheckResult, float]:
            start = time.perf_counter()
            try:
                res = await asyncio.wait_for(c.fn(), timeout=5)
            except Exception as exc:  # noqa: BLE001 — never let a check crash the endpoint
                res = CheckResult(Status.UNHEALTHY, str(exc))
            return c.name, res, (time.perf_counter() - start) * 1000

        results = await asyncio.gather(*(_run(c) for c in checks))
        overall = max((r.status for _, r, _ in results), default=Status.HEALTHY)
        return {
            "status": overall.name,
            "checks": {
                name: {"status": r.status.name, "description": r.description,
                       "duration_ms": round(ms, 1), **({"data": r.data} if r.data else {})}
                for name, r, ms in results
            },
        }
```

---

## Built-in checks

```python
# src/<package>/infrastructure/health/checks.py
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .registry import CheckResult, Status


def database_check(engine: AsyncEngine):
    async def check() -> CheckResult:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return CheckResult(Status.HEALTHY, "database reachable")
    return check


def url_check(url: str, *, degraded_on_fail: bool = True):
    import httpx

    async def check() -> CheckResult:
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(url)
        if resp.is_success:
            return CheckResult(Status.HEALTHY, f"{url} ok")
        bad = Status.DEGRADED if degraded_on_fail else Status.UNHEALTHY
        return CheckResult(bad, f"{url} returned {resp.status_code}")
    return check


def redis_check(client):  # redis.asyncio.Redis
    async def check() -> CheckResult:
        await client.ping()
        return CheckResult(Status.HEALTHY, "redis reachable")
    return check


def migrations_check(engine: AsyncEngine):
    """Custom check: warn (DEGRADED) if Alembic has un-applied revisions."""
    async def check() -> CheckResult:
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory
        from alembic.config import Config

        def _current(sync_conn):
            return MigrationContext.configure(sync_conn).get_current_revision()

        async with engine.connect() as conn:
            current = await conn.run_sync(_current)
        head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
        if current != head:
            return CheckResult(Status.DEGRADED, "pending migrations",
                               data={"current": current, "head": head})
        return CheckResult(Status.HEALTHY, "schema up to date")
    return check
```

---

## Registration + endpoints

```python
# src/<package>/api/health.py
from fastapi import APIRouter, Response, status

from ..infrastructure.health.checks import database_check, migrations_check, url_check
from ..infrastructure.health.registry import HealthRegistry

router = APIRouter(tags=["Health"])


def build_registry(engine, auth_url: str) -> HealthRegistry:
    reg = HealthRegistry()
    reg.add("postgresql", database_check(engine), tags={"db", "ready"})
    reg.add("migrations", migrations_check(engine), tags={"db", "ready"})
    reg.add("auth-service", url_check(auth_url), tags={"external", "ready"})
    return reg


def register_health(router: APIRouter, reg: HealthRegistry) -> None:
    @router.get("/health/live")
    async def live() -> dict:                       # liveness: no dependencies
        return {"status": "HEALTHY"}

    @router.get("/health/ready")
    async def ready(response: Response) -> dict:    # readiness: only "ready"-tagged
        report = await reg.run(only_tag="ready")
        if report["status"] == "UNHEALTHY":
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return report

    @router.get("/health")
    async def full(response: Response) -> dict:
        report = await reg.run()
        if report["status"] == "UNHEALTHY":
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return report
```

> Return **503** when unhealthy so Kubernetes / load balancers act on it. Liveness must be cheap and dependency-free, or a transient DB blip will kill an otherwise-healthy pod.

---

## Kubernetes probes

```yaml
livenessProbe:
  httpGet: { path: /health/live, port: 8000 }
  initialDelaySeconds: 10
  periodSeconds: 30
readinessProbe:
  httpGet: { path: /health/ready, port: 8000 }
  initialDelaySeconds: 5
  periodSeconds: 10
```

---

## Critical Rules

1. **Liveness has no dependencies** — only "is the process responsive".
2. **Readiness checks critical deps** (DB, cache) and returns 503 when not ready.
3. **Time-box every check** (`asyncio.wait_for`) so a hung dependency can't hang the probe.
4. **Never let a check raise** out of the endpoint — convert to `UNHEALTHY`.
5. **Run checks concurrently** (`asyncio.gather`).
6. **Tag checks** and filter readiness by tag.
7. **Aggregate = worst status** across checks.
8. **Degraded for non-critical externals**; unhealthy only for must-haves.

---

## Related Skills

- `06-sqlalchemy-configuration` — the engine the DB check uses
- `24-logging-configuration` — log probe failures
- `07-fastapi-endpoints` — mounting the health router
