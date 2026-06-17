---
name: domain-events-generator
description: "Generates Domain Events and their handlers following DDD patterns. Implements event raising in entities, an in-process mediator for notifications, and the Outbox pattern for reliable, crash-safe event processing in Python."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: custom Mediator, SQLAlchemy, Pydantic, APScheduler
pattern: Domain-Driven Design, Outbox
---

# Domain Events Generator (Python)

## Overview

Domain Events capture something significant that happened in the domain:

- **Raised by entities** when state changes (never by handlers).
- **Handled by notification handlers** that react to the event.
- **Outbox pattern** for reliable, crash-safe delivery.
- **Decoupled** — the publisher does not know its subscribers.

### Pythonic mapping

| C# / .NET | Python |
|-----------|--------|
| `IDomainEvent : INotification` | `DomainEvent` base (frozen dataclass) + `INotificationHandler` Protocol |
| MediatR `IPublisher.Publish` | custom `Mediator.publish(event)` fanning out to handlers (see `02-cqrs-command-generator`) |
| `record ... : DomainEvent` | `@dataclass(frozen=True, kw_only=True)` subclass |
| `Type.GetType(message.Type)` (unsafe reflection) | a **name→type registry** populated by `@domain_event` (no arbitrary imports) |
| EF `SaveChangesAsync` outbox hook | `UnitOfWork.save_changes()` drains aggregate events into the outbox table |
| Quartz `IJob` | APScheduler job (see `15-apscheduler-background-jobs`) |

---

## Template: Domain Event base

```python
# src/<package>/domain/abstractions/domain_event.py
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol, TypeVar
from uuid import UUID, uuid4


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# kw_only=True lets subclasses add *required* fields without colliding with the
# defaulted metadata fields below — the classic dataclass-inheritance pitfall.
@dataclass(frozen=True, kw_only=True)
class DomainEvent:
    """Base for all domain events. Immutable; carries identity + timestamp."""

    event_id: UUID = field(default_factory=uuid4)
    occurred_on_utc: datetime = field(default_factory=_utcnow)


TEvent = TypeVar("TEvent", bound=DomainEvent, contravariant=True)


class INotificationHandler(Protocol[TEvent]):
    """A handler reacts to one event type. Many handlers per event are allowed."""

    async def handle(self, event: TEvent) -> None: ...
```

---

## Template: A type registry for safe (de)serialization

```python
# src/<package>/domain/abstractions/event_registry.py
from __future__ import annotations

from typing import TypeVar

from .domain_event import DomainEvent

_REGISTRY: dict[str, type[DomainEvent]] = {}
T = TypeVar("T", bound=type[DomainEvent])


def domain_event(cls: T) -> T:
    """Register an event under a stable name so the outbox can rebuild it
    WITHOUT importing arbitrary modules by name (which would be an RCE risk)."""
    name = cls.__name__
    if name in _REGISTRY and _REGISTRY[name] is not cls:
        raise ValueError(f"Duplicate domain event name: {name}")
    _REGISTRY[name] = cls
    return cls


def event_name(cls: type[DomainEvent]) -> str:
    return cls.__name__


def resolve_event(name: str) -> type[DomainEvent] | None:
    return _REGISTRY.get(name)
```

---

## Template: Specific events

```python
# src/<package>/domain/users/events.py
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from ..abstractions.domain_event import DomainEvent
from ..abstractions.event_registry import domain_event


@domain_event
@dataclass(frozen=True, kw_only=True)
class UserCreatedDomainEvent(DomainEvent):
    user_id: UUID


@domain_event
@dataclass(frozen=True, kw_only=True)
class UserUpdatedDomainEvent(DomainEvent):
    user_id: UUID
    property_name: str
    old_value: str | None
    new_value: str | None


@domain_event
@dataclass(frozen=True, kw_only=True)
class UserDeactivatedDomainEvent(DomainEvent):
    user_id: UUID
    reason: str


# Rich event — carry enough context that handlers need no extra queries.
@domain_event
@dataclass(frozen=True, kw_only=True)
class UserRegisteredDomainEvent(DomainEvent):
    user_id: UUID
    email: str
    name: str
    organization_id: UUID
```

---

## Template: Raising events in an entity

```python
class User(Entity):
    @classmethod
    def register(cls, email: str, name: str, org_id: UUID, created_at: datetime) -> Result["User"]:
        # ... validation ...
        user = cls(uuid4(), email, name, org_id, created_at)
        user.raise_event(UserRegisteredDomainEvent(
            user_id=user.id, email=email, name=name, organization_id=org_id))
        return Result.ok(user)

    def update_name(self, name: str, updated_at: datetime) -> Result[None]:
        if not name.strip():
            return Result.fail(UserErrors.NAME_REQUIRED)
        old = self._name
        self._name = name
        self._updated_at = updated_at
        self.raise_event(UserUpdatedDomainEvent(
            user_id=self.id, property_name="name", old_value=old, new_value=name))
        return Result.ok(None)
```

---

## Template: Notification handlers (one per side effect)

```python
# src/<package>/application/users/event_handlers.py
from __future__ import annotations

import structlog

from ...domain.users.events import UserRegisteredDomainEvent

log = structlog.get_logger(__name__)


class SendWelcomeEmailHandler:
    """Side effect: send the welcome email."""

    def __init__(self, email_service: IEmailService) -> None:
        self._email = email_service

    async def handle(self, event: UserRegisteredDomainEvent) -> None:
        log.info("sending_welcome_email", user_id=str(event.user_id))
        await self._email.send_welcome(event.email, event.name)


class CreateDefaultSettingsHandler:
    """Independent side effect: provision default settings."""

    def __init__(self, settings: IUserSettingsRepository, uow: IUnitOfWork) -> None:
        self._settings = settings
        self._uow = uow

    async def handle(self, event: UserRegisteredDomainEvent) -> None:
        self._settings.add(UserSettings.create_default(event.user_id))
        await self._uow.save_changes()
```

Handlers are registered with the mediator against their event type; `publish` fans out to all of them (and isolates failures so one handler crashing doesn't abort the others):

```python
# wiring (see 02-cqrs-command-generator for the Mediator)
mediator.subscribe(UserRegisteredDomainEvent, send_welcome_email_handler)
mediator.subscribe(UserRegisteredDomainEvent, create_default_settings_handler)
```

---

## Template: Outbox Pattern

### Outbox table (SQLAlchemy)

```python
# src/<package>/infrastructure/outbox/model.py
from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base


class OutboxMessage(Base):
    __tablename__ = "outbox_message"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    type: Mapped[str] = mapped_column(String(500))
    content: Mapped[dict] = mapped_column(JSONB)
    occurred_on_utc: Mapped[datetime]
    processed_on_utc: Mapped[datetime | None] = mapped_column(default=None)
    error: Mapped[str | None] = mapped_column(default=None)

    __table_args__ = (
        # Partial index: only the unprocessed backlog is indexed (matches the poll query).
        Index("ix_outbox_unprocessed", "occurred_on_utc",
              postgresql_where=text("processed_on_utc IS NULL")),
    )
```

### Draining events into the outbox at commit (Unit of Work)

```python
# src/<package>/infrastructure/unit_of_work.py
from __future__ import annotations

from datetime import datetime, timezone

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.abstractions.entity import Entity
from ..domain.abstractions.event_registry import event_name
from .outbox.model import OutboxMessage


class UnitOfWork:
    """Wraps an AsyncSession. ``save_changes`` converts pending domain events
    into outbox rows in the SAME transaction (the outbox guarantee)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, entity: Entity) -> None:
        self._session.add(entity)

    async def save_changes(self) -> None:
        self._enqueue_domain_events()
        await self._session.commit()

    def _enqueue_domain_events(self) -> None:
        # ``self._session.new | dirty | identity_map`` surfaces tracked aggregates.
        tracked: list[Entity] = [
            obj for obj in self._session.identity_map.values() if isinstance(obj, Entity)
        ]
        for entity in tracked:
            for event in entity.pull_domain_events():
                adapter = TypeAdapter(type(event))
                self._session.add(OutboxMessage(
                    type=event_name(type(event)),
                    content=adapter.dump_python(event, mode="json"),
                    occurred_on_utc=datetime.now(timezone.utc),
                ))
```

### Outbox processor (APScheduler job)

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

log = structlog.get_logger(__name__)
_BATCH = 20


async def process_outbox_messages(session: AsyncSession, mediator: Mediator) -> None:
    """Poll a batch of unprocessed messages, publish them, mark processed.
    Idempotent: each message is published at-least-once; handlers must dedup."""
    rows = (await session.execute(
        select(OutboxMessage)
        .where(OutboxMessage.processed_on_utc.is_(None))
        .order_by(OutboxMessage.occurred_on_utc)
        .limit(_BATCH)
        .with_for_update(skip_locked=True)   # safe for multiple workers
    )).scalars().all()

    for msg in rows:
        try:
            event_cls = resolve_event(msg.type)
            if event_cls is None:
                msg.error = f"Unknown event type: {msg.type}"
                msg.processed_on_utc = datetime.now(timezone.utc)
                continue
            event = TypeAdapter(event_cls).validate_python(msg.content)
            await mediator.publish(event)
            msg.processed_on_utc = datetime.now(timezone.utc)
            log.info("outbox_processed", message_id=str(msg.id), type=msg.type)
        except Exception as exc:  # noqa: BLE001 — record and retry next cycle
            log.error("outbox_failed", message_id=str(msg.id), error=str(exc))
            msg.error = repr(exc)

    await session.commit()
```

### Scheduling it (APScheduler)

```python
# see 15-apscheduler-background-jobs for full setup
scheduler.add_job(
    run_outbox_cycle,            # opens a session + calls process_outbox_messages
    "interval", seconds=10,
    id="process_outbox", max_instances=1, coalesce=True,  # ~ [DisallowConcurrentExecution]
)
```

---

## Event Naming Conventions

| Event type | Pattern | Example |
|------------|---------|---------|
| Created | `{Entity}CreatedDomainEvent` | `UserCreatedDomainEvent` |
| Updated | `{Entity}UpdatedDomainEvent` | `UserUpdatedDomainEvent` |
| Deleted | `{Entity}DeletedDomainEvent` | `UserDeletedDomainEvent` |
| Status change | `{Entity}{Status}DomainEvent` | `OrderShippedDomainEvent` |
| Action | `{Entity}{Action}DomainEvent` | `PaymentProcessedDomainEvent` |

---

## Critical Rules

1. **Events are immutable** — `@dataclass(frozen=True, kw_only=True)`.
2. **Past tense** — an event describes something that *happened*.
3. **Raised in the domain** — entities call `raise_event(...)`, never handlers.
4. **Handlers are independent** — one failing handler must not abort the others.
5. **Outbox for reliability** — events are persisted in the same transaction as the state change.
6. **Idempotent handlers** — the outbox is at-least-once; dedup on `event_id`.
7. **Events carry context** — enough data that handlers needn't re-query.
8. **One aggregate per event** — clear ownership.
9. **Register events** with `@domain_event` so the outbox can rebuild them safely.
10. **Never resolve types by arbitrary import** — use the registry.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: behavior on an event
@dataclass(frozen=True)
class UserCreatedDomainEvent:
    def send_email(self) -> None: ...   # events are data, not services

# ✅ CORRECT: pure data; a handler does the work
@dataclass(frozen=True, kw_only=True)
class UserCreatedDomainEvent(DomainEvent):
    user_id: UUID
    email: str

# ❌ WRONG: publishing the event from the command handler
async def handle(self, command):
    await self._mediator.publish(UserCreatedDomainEvent(user_id=user.id))
# ✅ CORRECT: the entity records it; the UoW/outbox publishes it
user.raise_event(UserCreatedDomainEvent(user_id=user.id, email=user.email))

# ❌ WRONG: resolving a type from an attacker-controllable string
cls = importlib.import_module(msg.type)   # RCE risk
# ✅ CORRECT: bounded registry lookup
cls = resolve_event(msg.type)
```

---

## Related Skills

- `04-domain-entity-generator` — entities that raise events
- `14-outbox-pattern` — full outbox infrastructure & guarantees
- `02-cqrs-command-generator` — the in-process `Mediator` (publish/subscribe)
- `15-apscheduler-background-jobs` — scheduling the outbox processor
