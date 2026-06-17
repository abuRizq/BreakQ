---
name: repository-pattern
description: "Generates Repository interfaces (domain) and SQLAlchemy 2.0 async implementations (infrastructure). One repository per aggregate root; persistence via the Unit of Work, never an in-repo commit."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: SQLAlchemy 2.0 (async)
---

# Repository Pattern Generator (Python)

## Overview

Repositories abstract data access for **aggregate roots**:

- **Contract** lives in the domain as a `typing.Protocol` (structural — no import of the impl).
- **Implementation** lives in infrastructure using a SQLAlchemy 2.0 `AsyncSession`.
- **One repository per aggregate root** — never per child entity.
- **No commit inside the repository** — the Unit of Work commits (see `09-domain-events-generator`).

| Method | Purpose | Returns |
|--------|---------|---------|
| `get_by_id` | by primary key | `Entity | None` |
| `get_by_name` | by business key | `Entity | None` |
| `list_active` | filtered list | `list[Entity]` |
| `exists` | existence check | `bool` |
| `add` / `update` / `remove` | track change (no commit) | `None` |

### EF Core → SQLAlchemy mapping

| EF Core | SQLAlchemy 2.0 async |
|---------|----------------------|
| `DbContext.Set<T>().FirstOrDefaultAsync` | `(await session.execute(select(T)...)).scalar_one_or_none()` |
| `.Include(e => e.Children)` | `.options(selectinload(T.children))` |
| `.AsSplitQuery()` | `selectinload` (already a separate SELECT) vs `joinedload` (one JOIN) |
| `.AsNoTracking()` (read-only) | use the **Core read path** (`03-cqrs-query-generator`); ORM is for write-side aggregates |
| `_dbContext.Add/Update/Remove` | `session.add(...)` / `session.delete(...)` |
| `SaveChangesAsync` | `UnitOfWork.save_changes()` — **not** in the repo |

---

## Template: Repository contract (domain)

```python
# src/<package>/domain/orders/repository.py
from __future__ import annotations

from typing import Protocol
from uuid import UUID

from .order import Order, OrderItem


class IOrderRepository(Protocol):
    # ── reads ────────────────────────────────────────────────────────────
    async def get_by_id(self, id: UUID) -> Order | None: ...
    async def get_by_id_with_details(self, id: UUID) -> Order | None: ...
    async def get_by_name(self, name: str) -> Order | None: ...
    async def list_by_org(self, org_id: UUID) -> list[Order]: ...
    async def list_active(self) -> list[Order]: ...
    async def exists(self, id: UUID) -> bool: ...
    async def exists_by_name(self, name: str) -> bool: ...

    # child entities are reached THROUGH the root — no separate child repo
    async def get_item(self, order_id: UUID, item_id: UUID) -> OrderItem | None: ...

    # ── writes (track only; the UoW commits) ─────────────────────────────
    def add(self, order: Order) -> None: ...
    def add_range(self, orders: list[Order]) -> None: ...
    def update(self, order: Order) -> None: ...      # often a no-op: the session tracks it
    def remove(self, order: Order) -> None: ...
```

---

## Template: Generic base repository

```python
# src/<package>/infrastructure/repositories/base.py
from __future__ import annotations

from typing import Generic, TypeVar
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.abstractions.entity import Entity

T = TypeVar("T", bound=Entity)


class Repository(Generic[T]):
    """Shared CRUD. Pass the mapped aggregate type at construction."""

    def __init__(self, session: AsyncSession, model: type[T]) -> None:
        self._session = session
        self._model = model

    async def get_by_id(self, id: UUID) -> T | None:
        return await self._session.get(self._model, id)   # identity-map aware

    async def exists(self, id: UUID) -> bool:
        stmt = select(exists().where(self._model.id == id))
        return bool((await self._session.execute(stmt)).scalar())

    def add(self, entity: T) -> None:
        self._session.add(entity)

    def add_range(self, entities: list[T]) -> None:
        self._session.add_all(entities)

    def update(self, entity: T) -> None:
        # SQLAlchemy auto-tracks dirty attributes on flush; explicit merge only
        # if the instance is detached.
        ...

    def remove(self, entity: T) -> None:
        # delete is async only when it needs to load; mark for deletion:
        self._session.sync_session.delete(entity) if False else None  # see note below
```

> **Note on `delete`:** with the async session use `await session.delete(entity)`. Expose `remove` as an `async` method when you need that, or pre-load the entity (the handler already has it) and call `self._session.delete(entity)` inside an async method. Keep the signature consistent with the Protocol.

---

## Template: Concrete repository (infrastructure)

```python
# src/<package>/infrastructure/repositories/order_repository.py
from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ...domain.orders.order import Order, OrderItem
from ...domain.orders.repository import IOrderRepository
from .base import Repository


class OrderRepository(Repository[Order], IOrderRepository):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, Order)

    # ── reads ────────────────────────────────────────────────────────────
    async def get_by_id_with_details(self, id: UUID) -> Order | None:
        stmt = (
            select(Order)
            .options(selectinload(Order.items))   # separate SELECT (≈ AsSplitQuery)
            .where(Order.id == id)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_by_name(self, name: str) -> Order | None:
        # case-insensitive match; prefer a functional/citext index (see 23-postgresql)
        stmt = select(Order).where(func.lower(Order.name) == name.lower())
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_by_org(self, org_id: UUID) -> list[Order]:
        stmt = select(Order).where(Order.organization_id == org_id).order_by(Order.name)
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_active(self) -> list[Order]:
        stmt = select(Order).where(Order.is_active.is_(True)).order_by(Order.name)
        return list((await self._session.execute(stmt)).scalars().all())

    async def exists_by_name(self, name: str) -> bool:
        from sqlalchemy import exists as sa_exists
        stmt = select(sa_exists().where(func.lower(Order.name) == name.lower()))
        return bool((await self._session.execute(stmt)).scalar())

    # ── child access through the aggregate root ──────────────────────────
    async def get_item(self, order_id: UUID, item_id: UUID) -> OrderItem | None:
        order = await self.get_by_id_with_details(order_id)
        return order.get_child(item_id) if order else None

    # ── writes ────────────────────────────────────────────────────────────
    async def remove(self, order: Order) -> None:  # async to satisfy the async delete
        await self._session.delete(order)
```

---

## Template: Specification support

Implement the Specification pattern (`20-specification-pattern`) by translating a spec into a SQLAlchemy `select`:

```python
# src/<package>/infrastructure/repositories/evaluator.py
from sqlalchemy import select

from ...domain.abstractions.specification import Specification


def apply_spec(model, spec: Specification):
    stmt = select(model)
    for clause in spec.criteria:          # list of SQLAlchemy boolean expressions
        stmt = stmt.where(clause)
    for rel in spec.includes:             # list of relationship attrs
        from sqlalchemy.orm import selectinload
        stmt = stmt.options(selectinload(rel))
    if spec.order_by is not None:
        stmt = stmt.order_by(spec.order_by)
    if spec.is_paging_enabled:
        stmt = stmt.offset(spec.skip).limit(spec.take)
    return stmt


class OrderRepository(Repository[Order], IOrderRepository):
    async def list_spec(self, spec: Specification) -> list[Order]:
        stmt = apply_spec(Order, spec)
        return list((await self._session.execute(stmt)).scalars().all())

    async def count_spec(self, spec: Specification) -> int:
        from sqlalchemy import func, select
        stmt = select(func.count()).select_from(apply_spec(Order, spec).subquery())
        return (await self._session.execute(stmt)).scalar_one()
```

---

## Registration (composition root)

```python
# src/<package>/infrastructure/configure.py
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

def add_persistence(container, connection_string: str) -> None:
    engine = create_async_engine(connection_string, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    # request-scoped session → UoW + repositories share the SAME session
    container.session = session_factory
    container.uow = lambda: UnitOfWork(container.current_session)
    container.orders = lambda: OrderRepository(container.current_session)
    container.database = Database(engine)        # read-side Core (see 03-cqrs)
```

> All repositories in one request **must share one `AsyncSession`** so they enlist in the same transaction the Unit of Work commits. With FastAPI, yield the session from a dependency (see `dependencies.py`).

---

## Query Optimization

```python
# Read-only display data → use the Core read path, not the ORM (no identity map)
#   see 03-cqrs-query-generator

# Selective loading: one method per shape — don't over-fetch
async def get_by_id(self, id):                       # bare
    return await self._session.get(Order, id)
async def get_by_id_with_items(self, id):            # + collection
    stmt = select(Order).options(selectinload(Order.items)).where(Order.id == id)
    return (await self._session.execute(stmt)).scalar_one_or_none()

# joinedload → one JOIN (good for many-to-one); selectinload → separate IN query
#   (good for one-to-many collections, avoids row explosion)
```

---

## Critical Rules

1. **Repository per aggregate root** — not per child entity.
2. **No commit in the repository** — the Unit of Work owns the transaction boundary.
3. **Contract in domain (`Protocol`)**, implementation in infrastructure.
4. **`await session.delete(...)` for removal**; `session.add(...)` for inserts.
5. **`None` means not-found** — the handler decides what to do.
6. **Read-only display data → the Core read path** (no ORM tracking overhead).
7. **`selectinload`/`joinedload` deliberately** — don't eager-load everything.
8. **Avoid unfiltered `select(Model)`** at scale — always filter/paginate.
9. **Reach child entities through the root** — no child repositories.
10. **Share one session per request** so the UoW commits one transaction.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: committing inside the repository
def add(self, order):
    self._session.add(order)
    asyncio.create_task(self._session.commit())   # never
# ✅ CORRECT: just track; the UoW commits
def add(self, order):
    self._session.add(order)

# ❌ WRONG: returning a live query/Select to callers
def get_all(self):
    return select(Order)            # leaks query construction
# ✅ CORRECT: return materialized objects
async def list_active(self) -> list[Order]:
    return list((await self._session.execute(select(Order))).scalars().all())

# ❌ WRONG: business logic in the repository
async def get_active_by_id(self, id):
    o = await self.get_by_id(id)
    if o and not o.is_active:
        raise BusinessError("inactive")   # not the repo's job
    return o
# ✅ CORRECT: return the entity; the handler enforces rules

# ❌ WRONG: a repository per child entity
class IOrderItemRepository(Protocol): ...
# ✅ CORRECT: access items via IOrderRepository.get_item(order_id, item_id)
```

---

## Related Skills

- `04-domain-entity-generator` — the aggregates these repositories load
- `06-sqlalchemy-configuration` — imperative mapping & relationships
- `02-cqrs-command-generator` — handlers that use repositories + the UoW
- `20-specification-pattern` — composable query criteria
