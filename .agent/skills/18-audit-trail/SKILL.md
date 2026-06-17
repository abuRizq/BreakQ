---
name: audit-trail
description: "Automatic audit trail for entities with SQLAlchemy — Auditable/SoftDeletable mixins, a before_flush session listener that stamps created/updated/deleted by+at from the current-user contextvar, and a soft-delete read filter."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: SQLAlchemy 2.0
pattern: Auditing, Change Tracking
---

# Audit Trail (Python)

## Overview

Automatically populate `created_at/by`, `updated_at/by`, and soft-delete fields on every save — no per-handler boilerplate.

| .NET | Python / SQLAlchemy |
|------|---------------------|
| `IAuditable` / `ISoftDeletable` | `Auditable` / `SoftDeletable` marker mixins |
| `AuditableEntity` base | audit columns on the `Table` + the mixin marker |
| `AuditSaveChangesInterceptor` | a `before_flush` **session** event listener |
| current-user from `HttpContext` | a `current_user_id` **contextvar** (set in middleware) |
| `HasQueryFilter(!IsDeleted)` | a `do_orm_execute` listener with `with_loader_criteria` |

The interceptor inspects the session's pending changes on flush and stamps the fields — exactly the `SaveChanges` interceptor pattern.

---

## Markers & current-user context

```python
# src/<package>/domain/abstractions/auditing.py
from datetime import datetime
from uuid import UUID


class Auditable:
    """Marker for entities carrying audit columns (set by the listener)."""
    created_at_utc: datetime
    created_by: UUID | None
    updated_at_utc: datetime | None
    updated_by: UUID | None


class SoftDeletable:
    """Marker for entities that are flagged deleted, never hard-deleted."""
    is_deleted: bool
    deleted_at_utc: datetime | None
    deleted_by: UUID | None
```

```python
# src/<package>/infrastructure/auditing/context.py
from contextvars import ContextVar
from uuid import UUID

# set per request by auth middleware; None for system/background operations
current_user_id: ContextVar[UUID | None] = ContextVar("current_user_id", default=None)
```

Audit columns live on the Table (imperative mapping, `06-sqlalchemy-configuration`):

```python
from sqlalchemy import Boolean, Column, DateTime, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID

AUDIT_COLUMNS = [
    Column("created_at_utc", DateTime(timezone=True), nullable=False),
    Column("created_by", PgUUID(as_uuid=True)),
    Column("updated_at_utc", DateTime(timezone=True)),
    Column("updated_by", PgUUID(as_uuid=True)),
]
SOFT_DELETE_COLUMNS = [
    Column("is_deleted", Boolean, nullable=False, server_default=text("false")),
    Column("deleted_at_utc", DateTime(timezone=True)),
    Column("deleted_by", PgUUID(as_uuid=True)),
]
```

---

## The audit listener (the SaveChanges interceptor equivalent)

```python
# src/<package>/infrastructure/auditing/listener.py
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import event
from sqlalchemy.orm import Session

from ...domain.abstractions.auditing import Auditable, SoftDeletable
from .context import current_user_id


@event.listens_for(Session, "before_flush")
def _stamp_audit(session: Session, flush_context, instances) -> None:
    now = datetime.now(timezone.utc)
    user = current_user_id.get()

    for obj in session.new:                       # INSERT
        if isinstance(obj, Auditable):
            obj.created_at_utc = now
            obj.created_by = user
            obj.updated_at_utc = now
            obj.updated_by = user

    for obj in session.dirty:                     # UPDATE
        if isinstance(obj, Auditable) and session.is_modified(obj, include_collections=False):
            obj.updated_at_utc = now
            obj.updated_by = user

    # convert hard deletes of SoftDeletable into soft deletes
    for obj in list(session.deleted):
        if isinstance(obj, SoftDeletable):
            obj.is_deleted = True
            obj.deleted_at_utc = now
            obj.deleted_by = user
            session.add(obj)                      # resurrect from the delete set → becomes UPDATE
```

> `before_flush` runs in the same transaction as the write, so audit data commits atomically with the change. The listener is registered once on the `Session` class (`propagate` not needed for session events).

---

## Soft-delete read filter (the global query filter)

Reuse the `do_orm_execute` filter from `06-sqlalchemy-configuration` so `SELECT`s exclude soft-deleted rows by default, with an opt-out:

```python
@event.listens_for(Session, "do_orm_execute")
def _filter_deleted(state) -> None:
    if state.is_select and not state.execution_options.get("include_deleted", False):
        state.statement = state.statement.options(
            with_loader_criteria(SoftDeletable, lambda c: c.is_deleted.is_(False),
                                 include_aliases=True))
# opt out: session.execute(stmt, execution_options={"include_deleted": True})
```

---

## Setting the current user (middleware)

```python
# src/<package>/api/middleware.py
from ..infrastructure.auditing.context import current_user_id


class AuditContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        token = None
        if (user := getattr(request.state, "user", None)) is not None:
            token = current_user_id.set(user.id)
        try:
            return await call_next(request)
        finally:
            if token is not None:
                current_user_id.reset(token)
```

For background jobs, leave it `None` (system) or `set(...)` a service-account id explicitly.

---

## Critical Rules

1. **Stamp in `before_flush`** — atomic with the write, no per-handler code.
2. **Current user via a contextvar** — coroutine/task-safe (not thread-local) under async.
3. **Soft-delete by converting deletes** — never hard-delete `SoftDeletable` rows.
4. **Default-filter soft-deleted rows** on read, with an explicit `include_deleted` escape hatch.
5. **UTC timestamps** with `timezone=True` columns.
6. **`created_*` set once** (on insert); `updated_*` on every modification.
7. **`None` user = system/background** — record it deliberately.
8. **Register listeners once at startup** (import the listener module).
9. **Audit columns are infra concerns** — keep them off the pure domain class (imperative mapping).
10. **For full change history** (old/new values), add a separate `audit_log` table written from the same listener.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: stamping audit fields by hand in every handler
order.created_at = now(); order.created_by = user_id
# ✅ CORRECT: the before_flush listener does it for all Auditable entities

# ❌ WRONG: thread-local current user under async (leaks across tasks)
threading.local().user_id = uid
# ✅ CORRECT: contextvar
current_user_id.set(uid)

# ❌ WRONG: hard-deleting auditable data
await session.delete(invoice)                 # gone, no trail
# ✅ CORRECT: SoftDeletable → listener flips is_deleted, keeps the row
```

---

## Related Skills

- `06-sqlalchemy-configuration` — audit columns & the soft-delete read filter
- `12-jwt-authentication` — supplies the current user for the contextvar
- `24-logging-configuration` — contextvars pattern for request context
- `04-domain-entity-generator` — the entities being audited
