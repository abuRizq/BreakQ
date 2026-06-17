---
name: logging-configuration
description: "Structured logging with structlog over the stdlib logging module — JSON in prod / pretty console in dev, per-module loggers, contextvars-based correlation & user enrichment, request-logging middleware, and per-namespace levels. The Serilog/ILogger<T> equivalent."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: structlog
---

# Logging Configuration (Python)

## Overview

`structlog` is the Pythonic Serilog: structured, key-value, processor-pipeline logging that sits on top of the stdlib `logging` module (so framework/library logs flow through the same sinks).

| .NET / Serilog | Python / structlog |
|----------------|--------------------|
| `ILogger<T>` (category = type name) | `structlog.get_logger(__name__)` (category = module) |
| `_logger.LogInformation("...{X}", x)` | `log.info("event_name", x=x)` (kwargs, not interpolation) |
| `Enrich.FromLogContext` / `BeginScope` | `structlog.contextvars.bind_contextvars(...)` / `log.bind(...)` |
| correlation-id enricher | bind `request_id` in middleware/behavior |
| `WriteTo.Console/File/Seq` | stdlib handlers (console/file/`python-json-logger`/OTLP) |
| per-namespace `MinimumLevel.Override` | `logging.getLogger("sqlalchemy").setLevel(...)` |
| `LoggerMessage` source generators | not needed — structlog is already low-overhead & lazy |

---

## One-time configuration

```python
# src/<package>/infrastructure/logging.py
from __future__ import annotations

import logging
import sys

import structlog


def configure_logging(*, level: str = "INFO", json_logs: bool = True) -> None:
    """Call ONCE at startup. JSON for prod, pretty console for dev."""
    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)
    shared = [
        structlog.contextvars.merge_contextvars,   # pulls request_id/user_id from contextvars
        structlog.processors.add_log_level,
        timestamper,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,       # render exc_info into the event
    ]
    renderer = (structlog.processors.JSONRenderer() if json_logs
                else structlog.dev.ConsoleRenderer(colors=True))

    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, level)),
        cache_logger_on_first_use=True,
    )

    # route stdlib logging (FastAPI, SQLAlchemy, uvicorn) through the same renderer
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared, processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer]))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # per-namespace levels (the MinimumLevel.Override equivalent)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
```

---

## Using a logger (the `ILogger<T>` pattern)

```python
import structlog

from ..domain.abstractions.result import Result

log = structlog.get_logger(__name__)   # module-named logger == category


class OrderService:
    async def process(self, order_id) -> Result["Order"]:
        log.info("processing_order", order_id=str(order_id))   # structured, not interpolated
        order = await self._orders.get_by_id(order_id)
        if order is None:
            log.warning("order_not_found", order_id=str(order_id))
            return Result.fail(OrderErrors.not_found_by_id(order_id))
        log.info("order_retrieved", order_id=str(order_id),
                 status=order.status, total=str(order.total))
        return Result.ok(order)
```

Log exceptions with `log.exception(...)` (auto-attaches the traceback) or `log.error(..., exc_info=True)` — never put the exception text in the event name:

```python
try:
    ...
except Exception:
    log.exception("order_processing_failed", order_id=str(order_id))
    raise
```

---

## Correlation id & user enrichment (contextvars)

Bind once per request; every log line in that request/task automatically carries the keys (the `FromLogContext`/correlation-enricher equivalent):

```python
# src/<package>/api/middleware.py
import uuid

import structlog
from starlette.middleware.base import BaseHTTPMiddleware


class CorrelationMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        cid = request.headers.get("X-Correlation-ID", str(uuid.uuid4()))
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(correlation_id=cid, path=request.url.path)
        if (user := getattr(request.state, "user", None)) is not None:
            structlog.contextvars.bind_contextvars(user_id=str(user.id))
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = cid
        return response
```

> `contextvars` are coroutine/task-local — safe under async concurrency, unlike a thread-local. The Mediator logging behavior (`10-pipeline-behaviors`) binds `request_id` the same way.

---

## Scoped logging (the `BeginScope` equivalent)

```python
log = structlog.get_logger(__name__)

async def handle(self, command):
    blog = log.bind(order_id=str(command.order_id), operation="process_order")
    blog.info("started")            # every line off `blog` carries order_id + operation
    await self._validate(command)
    blog.info("completed")
```

---

## Request-logging middleware

```python
import time

import structlog
from starlette.middleware.base import BaseHTTPMiddleware

log = structlog.get_logger("http")


class AccessLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        log.info("http_request", method=request.method, path=request.url.path,
                 status=response.status_code,
                 elapsed_ms=round((time.perf_counter() - start) * 1000, 2))
        return response
```

---

## Centralized sinks

Ship JSON logs to stdout and let the platform collect them (12-factor). For Seq/Elastic/Datadog/OTLP, add a handler:

- **File rotation**: `logging.handlers.TimedRotatingFileHandler`.
- **OpenTelemetry**: `opentelemetry-sdk` `LoggingHandler` → OTLP exporter.
- **JSON to stdout** (default above) → scraped by Fluent Bit / Loki / CloudWatch.

---

## Log levels

| Level | Use for |
|-------|---------|
| `debug` | development tracing |
| `info` | normal flow, important events |
| `warning` | unexpected-but-handled |
| `error` | failures needing attention (`exc_info`) |
| `critical` | system failures needing immediate action |

---

## Critical Rules

1. **`get_logger(__name__)`** — module-categorized loggers (the `ILogger<T>` analog).
2. **Key-value events, never f-strings** — `log.info("x_done", id=id)` not `f"x done {id}"`.
3. **`log.exception(...)`/`exc_info=True`** for errors — never stuff the traceback into the message.
4. **Configure once at startup**; route stdlib logging through structlog.
5. **Bind correlation/user via contextvars** so every line is traceable.
6. **Never log secrets/PII** — no passwords, tokens, full card numbers.
7. **Per-namespace levels** to silence chatty libraries.
8. **JSON in prod, console in dev.**
9. **`log.bind(...)` for operation scopes**; clear contextvars per request.
10. **Don't pre-check `isEnabled`** — filtering bound loggers drop disabled levels cheaply; only guard genuinely expensive argument computation.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: interpolated, unstructured
log.info(f"processing order {order_id}")
# ✅ CORRECT
log.info("processing_order", order_id=str(order_id))

# ❌ WRONG: logging secrets
log.info("login", email=email, password=password)
# ✅ CORRECT
log.info("login", email=email)

# ❌ WRONG: exception text in the message, no traceback
log.error(f"error: {exc}")
# ✅ CORRECT
log.exception("operation_failed")     # inside an except block

# ❌ WRONG: thread-local correlation under async (leaks across tasks)
threading.local().correlation_id = cid
# ✅ CORRECT: contextvars
structlog.contextvars.bind_contextvars(correlation_id=cid)
```

---

## Related Skills

- `10-pipeline-behaviors` — the Mediator logging behavior binds request ids
- `25-options-pattern` — `LoggingSettings` (level, json toggle)
- `17-health-checks` — operational monitoring
