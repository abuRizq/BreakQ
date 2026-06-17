---
name: domain-entity-generator
description: "Generates Domain Entities following DDD principles with factory methods, encapsulated state, domain events, and invariant protection. Supports aggregate roots, child entities, and value objects in Python."
version: 2.0.0
language: Python
framework: Python 3.11+
pattern: Domain-Driven Design
---

# Domain Entity Generator (Python)

## Overview

Generates Domain Entities following Domain-Driven Design (DDD):

- **Encapsulation** — state mutated only through named methods; attributes are "private" by convention (`_name`) with read-only `@property` accessors.
- **Factory methods** — `classmethod create(...)` returns a `Result`, never an invalid object.
- **Domain events** — significant state changes record events the application layer dispatches.
- **Rich domain model** — behavior lives in the entity, not in anemic service classes.
- **Invariant protection** — an entity that exists is valid.

### Pythonic mapping of the C# idioms

| C# / .NET | Python |
|-----------|--------|
| `public string Name { get; private set; }` | `_name: str` + `@property def name(self)` (no setter) |
| `private Entity() {}` for EF Core | imperative SQLAlchemy mapping reconstitutes private state — domain stays ORM-free (see `06-sqlalchemy-configuration`) |
| `record Email` value object | `@dataclass(frozen=True)` value object |
| `IReadOnlyCollection<T>` | property returning `tuple(...)` (a defensive copy) |
| `interface IRepository` | `typing.Protocol` (structural) or `abc.ABC` |
| `Guid` | `uuid.UUID` (`uuid4()`) |

> Inject a **clock** rather than calling `datetime.now()` inside the entity — keeps factories deterministic and testable. See `25-options-pattern`/`24-logging-configuration` for the `Clock` abstraction.

---

## Entity Structure

```
src/<package>/domain/<aggregate>/
├── <entity>.py            # aggregate root
├── <child_entity>.py      # child entity
├── errors.py              # typed errors
├── repository.py          # repository Protocol (contract only)
├── value_objects.py       # frozen value objects
└── events.py              # domain events
```

---

## Template: Entity base class

```python
# src/<package>/domain/abstractions/entity.py
from __future__ import annotations

from typing import Protocol, runtime_checkable
from uuid import UUID


@runtime_checkable
class DomainEvent(Protocol):
    """Marker protocol for domain events (frozen dataclasses implement it)."""


class Entity:
    """Base class for entities and aggregate roots.

    Identity equality: two entities are equal iff they are the same concrete
    type and share a non-null id.
    """

    def __init__(self, id: UUID) -> None:
        self._id = id
        self._domain_events: list[DomainEvent] = []

    @property
    def id(self) -> UUID:
        return self._id

    # ── Domain events ────────────────────────────────────────────────────
    def raise_event(self, event: DomainEvent) -> None:
        self._domain_events.append(event)

    def pull_domain_events(self) -> list[DomainEvent]:
        """Return and clear the buffered events (called by the UoW on save)."""
        events, self._domain_events = self._domain_events, []
        return events

    def clear_domain_events(self) -> None:
        self._domain_events.clear()

    # ── Identity equality ────────────────────────────────────────────────
    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if type(self) is not type(other):
            return False
        return self._id == other._id  # type: ignore[attr-defined]

    def __hash__(self) -> int:
        return hash((type(self), self._id))
```

---

## Template: Aggregate Root entity

```python
# src/<package>/domain/<aggregate>/<entity>.py
from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from ..abstractions.entity import Entity
from ..abstractions.result import Result
from .child_entity import ChildEntity
from .errors import EntityErrors
from .events import (
    ChildEntityAddedDomainEvent,
    EntityCreatedDomainEvent,
    EntityDeactivatedDomainEvent,
    EntityUpdatedDomainEvent,
)


class Aggregate(Entity):
    """Aggregate root. State is mutated only through the methods below."""

    def __init__(
        self,
        id: UUID,
        name: str,
        description: str | None,
        created_at: datetime,
    ) -> None:
        super().__init__(id)
        self._name = name
        self._description = description
        self._is_active = True
        self._created_at = created_at
        self._updated_at = created_at
        self._children: list[ChildEntity] = []

    # ── Read-only accessors ──────────────────────────────────────────────
    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str | None:
        return self._description

    @property
    def is_active(self) -> bool:
        return self._is_active

    @property
    def created_at(self) -> datetime:
        return self._created_at

    @property
    def updated_at(self) -> datetime:
        return self._updated_at

    @property
    def children(self) -> tuple[ChildEntity, ...]:
        """Defensive copy — callers cannot mutate the internal list."""
        return tuple(self._children)

    # ── Factory ──────────────────────────────────────────────────────────
    @classmethod
    def create(
        cls, name: str, description: str | None, created_at: datetime
    ) -> Result["Aggregate"]:
        if not name or not name.strip():
            return Result.fail(EntityErrors.NAME_REQUIRED)
        if len(name) > 100:
            return Result.fail(EntityErrors.NAME_TOO_LONG)

        aggregate = cls(uuid4(), name, description, created_at)
        aggregate.raise_event(EntityCreatedDomainEvent(aggregate.id))
        return Result.ok(aggregate)

    # ── Domain behavior ──────────────────────────────────────────────────
    def update(self, name: str, description: str | None, updated_at: datetime) -> Result[None]:
        if not name or not name.strip():
            return Result.fail(EntityErrors.NAME_REQUIRED)
        if len(name) > 100:
            return Result.fail(EntityErrors.NAME_TOO_LONG)

        self._name = name
        self._description = description
        self._updated_at = updated_at
        self.raise_event(EntityUpdatedDomainEvent(self.id))
        return Result.ok(None)

    def deactivate(self, updated_at: datetime) -> Result[None]:
        if not self._is_active:
            return Result.fail(EntityErrors.ALREADY_DEACTIVATED)
        self._is_active = False
        self._updated_at = updated_at
        self.raise_event(EntityDeactivatedDomainEvent(self.id))
        return Result.ok(None)

    def activate(self, updated_at: datetime) -> Result[None]:
        if self._is_active:
            return Result.fail(EntityErrors.ALREADY_ACTIVE)
        self._is_active = True
        self._updated_at = updated_at
        return Result.ok(None)

    # ── Child management (the root owns its children) ────────────────────
    def add_child(self, child: ChildEntity) -> Result[None]:
        if any(c.name == child.name for c in self._children):
            return Result.fail(EntityErrors.DUPLICATE_CHILD_NAME)
        self._children.append(child)
        self.raise_event(ChildEntityAddedDomainEvent(self.id, child.id))
        return Result.ok(None)

    def remove_child(self, child_id: UUID) -> Result[None]:
        child = next((c for c in self._children if c.id == child_id), None)
        if child is None:
            return Result.fail(EntityErrors.CHILD_NOT_FOUND)
        self._children.remove(child)
        return Result.ok(None)

    # ── Queries ──────────────────────────────────────────────────────────
    def has_active_children(self) -> bool:
        return any(c.is_active for c in self._children)

    def get_child(self, child_id: UUID) -> ChildEntity | None:
        return next((c for c in self._children if c.id == child_id), None)
```

---

## Template: Child entity

```python
# src/<package>/domain/<aggregate>/child_entity.py
from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from ..abstractions.entity import Entity


class ChildEntity(Entity):
    """Lives inside an aggregate; created and mutated via the root."""

    def __init__(
        self,
        id: UUID,
        parent_id: UUID,
        name: str,
        description: str | None,
        sort_order: int,
        created_at: datetime,
    ) -> None:
        super().__init__(id)
        self._parent_id = parent_id
        self._name = name
        self._description = description
        self._sort_order = sort_order
        self._is_active = True
        self._created_at = created_at
        self._updated_at = created_at

    @property
    def parent_id(self) -> UUID:
        return self._parent_id

    @property
    def name(self) -> str:
        return self._name

    @property
    def sort_order(self) -> int:
        return self._sort_order

    @property
    def is_active(self) -> bool:
        return self._is_active

    @classmethod
    def create(
        cls,
        parent_id: UUID,
        name: str,
        description: str | None,
        sort_order: int,
        created_at: datetime,
    ) -> "ChildEntity":
        return cls(uuid4(), parent_id, name, description, sort_order, created_at)

    def update(
        self, name: str, description: str | None, sort_order: int, updated_at: datetime
    ) -> None:
        self._name = name
        self._description = description
        self._sort_order = sort_order
        self._updated_at = updated_at

    def deactivate(self, updated_at: datetime) -> None:
        self._is_active = False
        self._updated_at = updated_at
```

---

## Template: Value objects (immutable, self-validating)

```python
# src/<package>/domain/<aggregate>/value_objects.py
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from ..abstractions.error import Error
from ..abstractions.result import Result

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True, slots=True)
class Email:
    """Immutable, validated email. Equality + hashing free via ``frozen``."""

    value: str

    @classmethod
    def create(cls, email: str) -> Result["Email"]:
        if not email or not email.strip():
            return Result.fail(Error("Email.Empty", "Email cannot be empty"))
        email = email.strip().lower()
        if len(email) > 255:
            return Result.fail(Error("Email.TooLong", "Email cannot exceed 255 characters"))
        if not _EMAIL_RE.match(email):
            return Result.fail(Error("Email.InvalidFormat", "Email format is invalid"))
        return Result.ok(cls(email))

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class Money:
    """Use ``Decimal`` for money — never float (binary rounding errors)."""

    amount: Decimal
    currency: str = "USD"

    @classmethod
    def create(cls, amount: Decimal | int | str, currency: str = "USD") -> Result["Money"]:
        amount = Decimal(str(amount))
        if amount < 0:
            return Result.fail(Error("Money.Negative", "Amount cannot be negative"))
        if len(currency) != 3:
            return Result.fail(Error("Money.InvalidCurrency", "Currency must be a 3-letter code"))
        quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return Result.ok(cls(quantized, currency.upper()))

    def add(self, other: "Money") -> "Money":
        if self.currency != other.currency:
            raise ValueError("Cannot add different currencies")  # programming error, not business
        return Money(self.amount + other.amount, self.currency)

    @classmethod
    def zero(cls, currency: str = "USD") -> "Money":
        return cls(Decimal("0.00"), currency)


@dataclass(frozen=True, slots=True)
class DateRange:
    start: datetime
    end: datetime

    @classmethod
    def create(cls, start: datetime, end: datetime) -> Result["DateRange"]:
        if end <= start:
            return Result.fail(Error("DateRange.Invalid", "End must be after start"))
        return Result.ok(cls(start, end))

    def contains(self, date: datetime) -> bool:
        return self.start <= date <= self.end

    def overlaps(self, other: "DateRange") -> bool:
        return self.start < other.end and self.end > other.start

    @property
    def duration_days(self) -> int:
        return (self.end - self.start).days
```

---

## Template: Domain errors

```python
# src/<package>/domain/<aggregate>/errors.py
from __future__ import annotations

from uuid import UUID

from ..abstractions.error import Error


class EntityErrors:
    NOT_FOUND = Error("Entity.NotFound", "The entity with the specified ID was not found")
    NAME_REQUIRED = Error("Entity.NameRequired", "Entity name is required")
    NAME_TOO_LONG = Error("Entity.NameTooLong", "Entity name cannot exceed 100 characters")
    ALREADY_EXISTS = Error("Entity.AlreadyExists", "An entity with this name already exists")
    ALREADY_DEACTIVATED = Error("Entity.AlreadyDeactivated", "The entity is already deactivated")
    ALREADY_ACTIVE = Error("Entity.AlreadyActive", "The entity is already active")
    CHILD_NOT_FOUND = Error("Entity.ChildNotFound", "The child was not found in this entity")
    DUPLICATE_CHILD_NAME = Error("Entity.DuplicateChildName", "A child with this name already exists")

    @staticmethod
    def not_found_by_id(entity_id: UUID) -> Error:
        return Error("Entity.NotFound", f"The entity with ID '{entity_id}' was not found")
```

---

## Template: Domain events

```python
# src/<package>/domain/<aggregate>/events.py
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class EntityCreatedDomainEvent:
    entity_id: UUID


@dataclass(frozen=True, slots=True)
class EntityUpdatedDomainEvent:
    entity_id: UUID


@dataclass(frozen=True, slots=True)
class EntityDeactivatedDomainEvent:
    entity_id: UUID


@dataclass(frozen=True, slots=True)
class ChildEntityAddedDomainEvent:
    entity_id: UUID
    child_id: UUID
```

---

## Template: Repository interface (contract only)

```python
# src/<package>/domain/<aggregate>/repository.py
from __future__ import annotations

from typing import Protocol
from uuid import UUID

from .entity import Aggregate


class IAggregateRepository(Protocol):
    """Contract lives in the domain; the EF-Core-equivalent implementation
    lives in infrastructure (see ``05-repository-pattern``)."""

    # Reads
    async def get_by_id(self, id: UUID) -> Aggregate | None: ...
    async def get_by_name(self, name: str) -> Aggregate | None: ...
    async def list_by_org(self, org_id: UUID) -> list[Aggregate]: ...
    async def exists(self, id: UUID) -> bool: ...

    # Writes (no commit here — the Unit of Work commits)
    def add(self, aggregate: Aggregate) -> None: ...
    def update(self, aggregate: Aggregate) -> None: ...
    def remove(self, aggregate: Aggregate) -> None: ...
```

---

## Critical DDD Rules

1. **No public setters** — expose read-only `@property`; mutate through named methods.
2. **Factory methods for creation** — `classmethod create(...)` returns `Result`.
3. **Domain events for state changes** — record via `raise_event(...)`.
4. **Entities are always valid** — invariants enforced in factories and methods.
5. **The aggregate root controls children** — never mutate `_children` from outside.
6. **Value objects are immutable** — `@dataclass(frozen=True)`.
7. **Repository per aggregate root** — not per child entity.
8. **No logic in property setters** — there are none; use methods.
9. **Return `Result`, don't raise** for business-rule violations.
10. **Persistence-ignorant** — no SQLAlchemy `Mapped[...]` columns on domain classes; use imperative mapping.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: mutable public attribute
class User:
    def __init__(self) -> None:
        self.name = ""          # anyone can reassign

# ✅ CORRECT: read-only property + intention-revealing method
class User(Entity):
    @property
    def name(self) -> str:
        return self._name
    def change_name(self, new_name: str, updated_at: datetime) -> Result[None]:
        if not new_name.strip():
            return Result.fail(UserErrors.NAME_REQUIRED)
        self._name = new_name
        self._updated_at = updated_at
        self.raise_event(UserNameChangedDomainEvent(self.id, new_name))
        return Result.ok(None)

# ❌ WRONG: leaking the internal list (callers can mutate it)
@property
def items(self) -> list[OrderItem]:
    return self._items
# ✅ CORRECT: return an immutable copy
@property
def items(self) -> tuple[OrderItem, ...]:
    return tuple(self._items)

# ❌ WRONG: raising for a business rule
if not name:
    raise ValueError("name required")
# ✅ CORRECT
if not name:
    return Result.fail(UserErrors.NAME_REQUIRED)

# ❌ WRONG: float for money
price = 19.99
# ✅ CORRECT
price = Decimal("19.99")
```

---

## Related Skills

- `05-repository-pattern` — implement the repository contract
- `06-sqlalchemy-configuration` — imperatively map entities to tables (keeps domain pure)
- `09-domain-events-generator` — dispatch and handle the events
- `08-result-pattern` — error handling in factories and methods
