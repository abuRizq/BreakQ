---
name: pipeline-behaviors
description: "Generates Mediator pipeline behaviors for cross-cutting concerns — logging, validation, exception handling, transactions, caching, performance, idempotency. Decorator/chain-of-responsibility around handlers; the MediatR IPipelineBehavior equivalent."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: custom Mediator, structlog
pattern: Decorator, Chain of Responsibility
---

# Mediator Pipeline Behaviors (Python)

## Overview

Behaviors run before/after **every** command or query handler. They are `async` callables matching the `Behavior` signature from `02-cqrs-command-generator`:

```python
async def behavior(request: object, next: Next) -> Result: ...
```

The Mediator folds them so the **first registered is outermost**. Because every handler returns `Result`, Python needs **none** of the C# reflection (`MakeGenericType`/`Activator`) that the .NET version used to fabricate `Result` vs `Result<T>` — a major simplification.

| Behavior | Purpose | Order |
|----------|---------|-------|
| logging | request/response + timing + correlation id | 1 (outer) |
| performance | warn on slow requests | 2 |
| validation | reject invalid input early | 3 |
| exception | convert unexpected exceptions to `Result.fail` | 4 |
| transaction | wrap commands in one DB transaction | 5 |
| caching | cache query results | 6 (inner) |

---

## Template: Logging behavior

```python
# src/<package>/application/behaviors/logging.py
from __future__ import annotations

import time
from contextvars import ContextVar
from uuid import uuid4

import structlog

from ..abstractions.messaging import Next
from ...domain.abstractions.result import Result

log = structlog.get_logger(__name__)
request_id_var: ContextVar[str] = ContextVar("request_id", default="")


async def logging_behavior(request: object, next: Next) -> Result:
    name = type(request).__name__
    rid = str(uuid4())
    token = request_id_var.set(rid)
    bound = log.bind(request_name=name, request_id=rid)
    bound.info("handling")
    start = time.perf_counter()
    try:
        result = await next()
        elapsed = (time.perf_counter() - start) * 1000
        bound.info("handled", elapsed_ms=round(elapsed, 1), success=result.is_success)
        return result
    except Exception:
        bound.error("handler_raised", elapsed_ms=round((time.perf_counter() - start) * 1000, 1))
        raise
    finally:
        request_id_var.reset(token)
```

---

## Template: Validation behavior

See `11-pydantic-validation` for the full version. In short:

```python
# src/<package>/application/behaviors/validation.py
def make_validation_behavior(validators: dict[type, object]):
    async def behavior(request: object, next: Next) -> Result:
        validator = validators.get(type(request))
        if validator is not None:
            res = await validator.validate(request)
            if not res.is_valid:
                detail = "; ".join(f"{e.field}: {e.message}" for e in res.errors)
                return Result.fail(Error("Validation.Failed", detail))
        return await next()
    return behavior
```

> No `CreateValidationResult<TResponse>` reflection: just return `Result.fail(...)` — the response type is always `Result`.

---

## Template: Exception-handling behavior

```python
# src/<package>/application/behaviors/exception.py
import structlog

from ..abstractions.messaging import Next
from ...domain.abstractions.error import Error
from ...domain.abstractions.result import Result

log = structlog.get_logger(__name__)


async def exception_behavior(request: object, next: Next) -> Result:
    """Last-resort net: convert an UNEXPECTED exception into a failed Result.
    Business errors should already be Result.fail — this catches bugs/I/O."""
    try:
        return await next()
    except Exception as exc:  # noqa: BLE001
        log.exception("unhandled_in_handler", request=type(request).__name__)
        return Result.fail(Error("Error.Unhandled", "An unexpected error occurred"))
        # NB: don't leak exc details to the client; the log has the full trace.
```

---

## Template: Transaction behavior (commands only)

```python
# src/<package>/application/behaviors/transaction.py
from sqlalchemy.ext.asyncio import AsyncSession

from ..abstractions.messaging import ICommand, Next
from ...domain.abstractions.result import Result


def make_transaction_behavior(get_session):  # get_session() -> request-scoped AsyncSession
    async def behavior(request: object, next: Next) -> Result:
        if not isinstance(request, ICommand):     # queries skip it (runtime "constraint")
            return await next()
        session: AsyncSession = get_session()
        if session.in_transaction():
            return await next()                   # already inside a tx → join it
        async with session.begin():               # commit on success, rollback on raise
            result = await next()
            if result.is_failure:
                await session.rollback()           # business failure ⇒ no partial writes
            return result
    return behavior
```

> The Unit of Work's `save_changes()` may also commit; choose **one** transaction owner. A common pattern: handlers call `uow.save_changes()` and you skip this behavior; or handlers never commit and this behavior owns the boundary. Don't do both.

---

## Template: Query caching behavior

```python
# src/<package>/application/behaviors/caching.py
from datetime import timedelta
from typing import Protocol, runtime_checkable

from ..abstractions.messaging import Next
from ...domain.abstractions.result import Result


@runtime_checkable
class ICacheableQuery(Protocol):
    @property
    def cache_key(self) -> str: ...
    @property
    def cache_ttl(self) -> timedelta: ...


def make_caching_behavior(cache):   # cache: redis.asyncio.Redis or in-memory adapter
    async def behavior(request: object, next: Next) -> Result:
        if not isinstance(request, ICacheableQuery):
            return await next()
        key = request.cache_key
        hit = await cache.get(key)
        if hit is not None:
            return Result.ok(hit)                 # your (de)serializer fills this in
        result = await next()
        if result.is_success and result.value is not None:
            await cache.set(key, result.value, ex=int(request.cache_ttl.total_seconds()))
        return result
    return behavior
```

A cacheable query just exposes the two attributes:

```python
@dataclass(frozen=True, slots=True)
class GetUserByIdQuery(IQuery["UserResponse | None"]):
    id: UUID
    @property
    def cache_key(self) -> str: return f"user:{self.id}"
    @property
    def cache_ttl(self) -> timedelta: return timedelta(minutes=10)
```

---

## Template: Performance behavior

```python
# src/<package>/application/behaviors/performance.py
import time

import structlog

from ..abstractions.messaging import Next
from ...domain.abstractions.result import Result

log = structlog.get_logger(__name__)
SLOW_MS = 500


async def performance_behavior(request: object, next: Next) -> Result:
    start = time.perf_counter()
    result = await next()
    elapsed = (time.perf_counter() - start) * 1000
    if elapsed > SLOW_MS:
        log.warning("slow_request", request=type(request).__name__, elapsed_ms=round(elapsed, 1))
    return result
```

---

## Template: Idempotency behavior (commands only)

```python
# src/<package>/application/behaviors/idempotency.py
from typing import Protocol, runtime_checkable
from uuid import UUID

from ..abstractions.messaging import ICommand, Next
from ...domain.abstractions.result import Result


@runtime_checkable
class IIdempotentCommand(Protocol):
    @property
    def idempotency_key(self) -> UUID: ...


def make_idempotency_behavior(store):   # store: persists key -> response
    async def behavior(request: object, next: Next) -> Result:
        if not (isinstance(request, ICommand) and isinstance(request, IIdempotentCommand)):
            return await next()
        key = request.idempotency_key
        if (cached := await store.get(key)) is not None:
            return cached                       # replay the original result
        result = await next()
        if result.is_success:
            await store.save(key, result)
        return result
    return behavior
```

---

## Registering behaviors (order = outer → inner)

```python
# src/<package>/application/configure.py
def add_behaviors(mediator: Mediator, container) -> None:
    mediator.add_behavior(logging_behavior)                                  # outermost
    mediator.add_behavior(performance_behavior)
    mediator.add_behavior(make_validation_behavior(container.validators))
    mediator.add_behavior(exception_behavior)
    mediator.add_behavior(make_transaction_behavior(container.get_session))
    mediator.add_behavior(make_caching_behavior(container.cache))            # innermost
```

```
request → logging → performance → validation → exception → transaction → caching → HANDLER
                                                                                      │
response ← logging ← performance ← validation ← exception ← transaction ← caching ←──┘
```

---

## Critical Rules

1. **Registration order matters** — first added is outermost.
2. **Behaviors observe, don't mutate** the request (it's a frozen dataclass anyway).
3. **Never swallow exceptions silently** — log, then convert to `Result.fail` or re-raise.
4. **One responsibility per behavior.**
5. **Runtime "constraints"** — gate command-only behaviors with `isinstance(request, ICommand)`.
6. **`async` all the way** — never `asyncio.run`/block inside a behavior.
7. **Transaction sits just outside the handler**, after validation.
8. **Cache queries, never commands.**
9. **Pick one transaction owner** (behavior *or* UoW), not both.
10. **Log at the right level** — info normal, warning slow, error failures.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: mutating the request
async def behavior(request, next):
    request.modified_at = now()      # frozen dataclass → raises; and it's wrong anyway
# ✅ CORRECT: observe only
async def behavior(request, next):
    log.info("processing", at=now()); return await next()

# ❌ WRONG: swallow + return a fake success
try: return await next()
except Exception: return Result.ok(None)
# ✅ CORRECT: log + fail
try: return await next()
except Exception:
    log.exception("handler_error"); return Result.fail(Error("Error.Unhandled", "..."))

# ❌ WRONG: blocking inside a behavior
result = asyncio.run(next())         # event-loop crash
# ✅ CORRECT
result = await next()

# ❌ WRONG: caching a command
if isinstance(request, ICommand): await cache.set(...)   # never cache writes
# ✅ CORRECT: only ICacheableQuery
```

---

## Related Skills

- `02-cqrs-command-generator` — the Mediator + `Behavior`/`Next` types
- `11-pydantic-validation` — the validation behavior
- `08-result-pattern` — the `Result` every behavior returns
- `24-logging-configuration` — structlog + correlation ids
