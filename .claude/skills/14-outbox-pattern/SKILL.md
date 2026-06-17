---
name: outbox-pattern
description: "Transactional Outbox for reliable, crash-safe domain-event delivery in Python — events persisted in the same DB transaction as the aggregate, then published asynchronously by an APScheduler poller with at-least-once delivery and idempotent handlers."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: SQLAlchemy 2.0, Pydantic, APScheduler
pattern: Transactional Outbox, Guaranteed Delivery
---

# Outbox Pattern (Python)

## Overview

The Outbox guarantees that domain events are delivered even if the process crashes right after a commit:

- **Atomic** — the outbox row is written in the *same* transaction as the aggregate change.
- **Guaranteed (at-least-once)** — a poller publishes rows after commit; survives restarts.
- **Eventually consistent** — async processing with retry.
- **Idempotent** — handlers dedup on `event_id` because the same row may be delivered twice.

> Core mechanics (table, UoW drain, processor, safe type registry) are in `09-domain-events-generator`. This skill is the dedicated, complete infrastructure + the delivery guarantees and failure handling.

| .NET | Python |
|------|--------|
| `OutboxMessage` + EF config | SQLAlchemy `OutboxMessage` model + partial index |
| `SaveChangesAsync` outbox hook | `UnitOfWork.save_changes()` drains aggregate events |
| `ProcessOutboxMessagesJob` (Quartz) | APScheduler job (`15-apscheduler-background-jobs`) |
| `Type.GetType` reflection | a name→type registry (`@domain_event`) — no arbitrary imports |
| `IdempotentDomainEventHandler` | `consumed_message` dedup table |

---

## Outbox table

```python
# src/<package>/infrastructure/outbox/model.py
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base


class OutboxMessage(Base):
    __tablename__ = "outbox_message"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    type: Mapped[str] = mapped_column(String(500))          # registered event name
    content: Mapped[dict] = mapped_column(JSONB)
    occurred_on_utc: Mapped[datetime]
    processed_on_utc: Mapped[datetime | None] = mapped_column(default=None)
    error: Mapped[str | None] = mapped_column(default=None)
    attempts: Mapped[int] = mapped_column(default=0)

    __table_args__ = (
        Index("ix_outbox_unprocessed", "occurred_on_utc",
              postgresql_where=text("processed_on_utc IS NULL")),  # only the backlog is indexed
    )
```

---

## Atomic write: drain events in the Unit of Work

The same transaction that persists the aggregate also writes the outbox rows (see `09-domain-events-generator` for the full `UnitOfWork`). The key line:

```python
async def save_changes(self) -> None:
    self._enqueue_domain_events()   # aggregate.pull_domain_events() -> OutboxMessage rows
    await self._session.commit()    # ONE transaction: state change + outbox rows
```

If the commit fails, neither the state change nor the events persist — that's the whole point.

---

## Async processor (polled by APScheduler)

```python
# src/<package>/infrastructure/outbox/processor.py
from __future__ import annotations

from datetime import datetime, timezone

import structlog
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.abstractions.event_registry import resolve_event
from ..messaging import Mediator
from .model import OutboxMessage

log = structlog.get_logger("outbox")
_BATCH, _MAX_ATTEMPTS = 20, 5


async def process_outbox(session: AsyncSession, mediator: Mediator) -> None:
    rows = (await session.execute(
        select(OutboxMessage)
        .where(OutboxMessage.processed_on_utc.is_(None),
               OutboxMessage.attempts < _MAX_ATTEMPTS)
        .order_by(OutboxMessage.occurred_on_utc)
        .limit(_BATCH)
        .with_for_update(skip_locked=True)      # safe for N concurrent workers
    )).scalars().all()

    for msg in rows:
        msg.attempts += 1
        try:
            cls = resolve_event(msg.type)
            if cls is None:
                msg.error = f"Unknown event type: {msg.type}"
                msg.processed_on_utc = datetime.now(timezone.utc)   # poison → don't retry
                continue
            event = TypeAdapter(cls).validate_python(msg.content)
            await mediator.publish(event)        # fans out to all handlers
            msg.processed_on_utc = datetime.now(timezone.utc)
            msg.error = None
        except Exception as exc:  # noqa: BLE001 — record; retried next cycle (or poison after max)
            msg.error = repr(exc)
            log.error("outbox_publish_failed", id=str(msg.id), attempts=msg.attempts)

    await session.commit()
```

Schedule it (full setup in `15-apscheduler-background-jobs`):

```python
scheduler.add_job(run_outbox_cycle, "interval", seconds=10,
                  id="process_outbox", max_instances=1, coalesce=True)
```

---

## Idempotent consumption (handle at-least-once delivery)

A row may be published twice (crash between `publish` and `commit`). Make handlers idempotent by recording consumed `(event_id, handler)` pairs:

```python
# src/<package>/infrastructure/outbox/idempotency.py
from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base


class ConsumedMessage(Base):
    __tablename__ = "consumed_message"
    event_id: Mapped[str] = mapped_column(String, primary_key=True)
    handler: Mapped[str] = mapped_column(String, primary_key=True)


def idempotent(handler):
    """Wrap a notification handler so it runs at most once per (event_id, handler)."""
    async def wrapped(event) -> None:
        key = (str(event.event_id), type(handler).__name__)
        if await _already_consumed(*key):
            return
        await handler.handle(event)
        await _mark_consumed(*key)
    return wrapped
```

---

## Delivery guarantees

- **At-least-once**, never zero: the outbox row is committed atomically with the change; the poller retries until `processed_on_utc` is set.
- **Not exactly-once**: handlers must be idempotent (dedup table above, or naturally idempotent operations).
- **Ordering**: per the poll `ORDER BY occurred_on_utc`; for strict per-aggregate ordering, partition the poll by aggregate id.
- **Poison messages**: capped `attempts` + recorded `error` so a bad event can't block the queue; alert on `attempts >= max`.

---

## Critical Rules

1. **Write the outbox in the same transaction** as the state change — the core invariant.
2. **Never publish events directly from a handler** — record on the entity; the UoW/outbox publishes.
3. **`with_for_update(skip_locked=True)`** so multiple workers don't double-process.
4. **Idempotent handlers** — at-least-once means duplicates happen.
5. **Cap retries + record errors**; isolate poison messages.
6. **Resolve event types via the registry**, never arbitrary import (RCE risk).
7. **Mark `processed_on_utc`** on success; the partial index keeps the poll fast.
8. **Tune batch size / interval** for throughput vs. latency.
9. **Monitor backlog** (`COUNT(*) WHERE processed_on_utc IS NULL`).
10. **Prune** processed rows periodically (a scheduled cleanup job).

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: publish to the broker, THEN commit (crash between = lost event)
await broker.publish(event)
await session.commit()
# ✅ CORRECT: commit the outbox row atomically; a poller publishes later

# ❌ WRONG: non-idempotent handler under at-least-once delivery
async def handle(self, e): await self.charge_card(e.amount)   # double charge on redelivery
# ✅ CORRECT: dedup on event_id (ConsumedMessage) or use an idempotent operation

# ❌ WRONG: no retry cap → a poison event blocks the queue forever
# ✅ CORRECT: attempts < MAX, record error, alert
```

---

## Related Skills

- `09-domain-events-generator` — events, registry, UoW drain, base processor
- `15-apscheduler-background-jobs` — scheduling the poller
- `06-sqlalchemy-configuration` — the outbox table mapping & partial index
- `02-cqrs-command-generator` — the `Mediator` that publishes events
