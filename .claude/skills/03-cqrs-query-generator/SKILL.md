---
name: cqrs-query-generator
description: "Generates CQRS Queries with Handlers and Pydantic response DTOs for read operations. Uses SQLAlchemy Core (raw parameterized SQL) for optimized reads, bypassing the ORM/domain model for performance."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: custom Mediator, SQLAlchemy (Core), Pydantic
---

# CQRS Query Generator (Python)

## Overview

Queries are **read-only** and return DTOs, never domain entities. The write side uses the ORM (SQLAlchemy ORM, see `06-sqlalchemy-configuration`); the read side uses **SQLAlchemy Core** with hand-written parameterized SQL — the Python equivalent of "use Dapper for reads" — to skip identity-map/change-tracking overhead.

- Queries **never** modify state.
- Use **SQLAlchemy Core** (`text(...)` + bound params) for projections.
- Return **Pydantic** response models (FastAPI serializes them directly).
- Dispatch through the same `Mediator` as commands (returns `Result[T]`).

| Query | Use case | Returns |
|-------|----------|---------|
| GetById | one row by id | `Result[Response | None]` |
| GetAll | list (optionally filtered) | `Result[list[Response]]` |
| GetPaged | paginated list | `Result[PagedList[Response]]` |
| Search | filtered results | `Result[list[Response]]` |

> **Pythonic win:** Postgres columns are `snake_case` and Python attributes are `snake_case`, so the C# habit of aliasing every column `AS PascalCase` disappears — map rows straight into Pydantic models.

---

## The read-side connection helper (the `ISqlConnectionFactory` equivalent)

```python
# src/<package>/application/abstractions/database.py
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


class Database:
    """Yields short-lived read connections from the shared async engine/pool."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[AsyncConnection]:
        async with self._engine.connect() as conn:   # auto-returns to the pool
            yield conn
```

---

## Template: Get-by-id query

```python
# src/<package>/application/users/get_user_by_id/query.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text

from ....domain.abstractions.result import Result
from ...abstractions.database import Database
from ...abstractions.messaging import IQuery


class UserResponse(BaseModel):
    id: UUID
    name: str
    description: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class GetUserByIdQuery(IQuery["UserResponse | None"]):
    id: UUID


class GetUserByIdQueryHandler:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def handle(self, query: GetUserByIdQuery) -> Result[UserResponse | None]:
        sql = text(
            "SELECT id, name, description, created_at, updated_at "
            "FROM users WHERE id = :id"
        )
        async with self._db.connect() as conn:
            row = (await conn.execute(sql, {"id": query.id})).mappings().first()
        return Result.ok(UserResponse.model_validate(dict(row)) if row else None)
```

---

## Template: Get-all query

```python
# src/<package>/application/users/get_all_users/query.py
from sqlalchemy import text


class UserListResponse(BaseModel):
    id: UUID
    name: str
    description: str | None


@dataclass(frozen=True, slots=True)
class GetAllUsersQuery(IQuery[list[UserListResponse]]):
    pass


class GetAllUsersQueryHandler:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def handle(self, query: GetAllUsersQuery) -> Result[list[UserListResponse]]:
        sql = text("SELECT id, name, description FROM users ORDER BY name ASC")
        async with self._db.connect() as conn:
            rows = (await conn.execute(sql)).mappings().all()
        return Result.ok([UserListResponse.model_validate(dict(r)) for r in rows])
```

---

## Template: Paginated query

```python
# src/<package>/application/users/get_users_paged/query.py
from sqlalchemy import text

from ...abstractions.pagination import PagedList


@dataclass(frozen=True, slots=True)
class GetUsersPagedQuery(IQuery["PagedList[UserResponse]"]):
    page_number: int = 1
    page_size: int = 20
    search_term: str | None = None


class GetUsersPagedQueryHandler:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def handle(self, query: GetUsersPagedQuery) -> Result[PagedList[UserResponse]]:
        offset = (query.page_number - 1) * query.page_size
        pattern = f"%{query.search_term}%" if query.search_term else None
        params = {"pattern": pattern, "limit": query.page_size, "offset": offset}

        count_sql = text(
            "SELECT COUNT(*) FROM users WHERE (:pattern IS NULL OR name ILIKE :pattern)"
        )
        data_sql = text(
            "SELECT id, name, description, created_at, updated_at FROM users "
            "WHERE (:pattern IS NULL OR name ILIKE :pattern) "
            "ORDER BY created_at DESC LIMIT :limit OFFSET :offset"
        )
        async with self._db.connect() as conn:
            total = (await conn.execute(count_sql, {"pattern": pattern})).scalar_one()
            rows = (await conn.execute(data_sql, params)).mappings().all()

        items = [UserResponse.model_validate(dict(r)) for r in rows]
        return Result.ok(PagedList(items=items, page_number=query.page_number,
                                   page_size=query.page_size, total_count=total))
```

### Validator (pagination)

```python
# src/<package>/application/users/get_users_paged/validator.py
class GetUsersPagedQueryValidator:
    async def validate(self, query: GetUsersPagedQuery) -> ValidationResult:
        errors: list[ValidationError] = []
        if query.page_number < 1:
            errors.append(ValidationError("page_number", "Must be at least 1"))
        if not (1 <= query.page_size <= 100):
            errors.append(ValidationError("page_size", "Must be between 1 and 100"))
        return ValidationResult.failure(errors) if errors else ValidationResult.success()
```

### Shared `PagedList` model

```python
# src/<package>/application/abstractions/pagination.py
from __future__ import annotations

from math import ceil
from typing import Generic, TypeVar

from pydantic import BaseModel, computed_field

T = TypeVar("T")


class PagedList(BaseModel, Generic[T]):
    items: list[T]
    page_number: int
    page_size: int
    total_count: int

    @computed_field
    @property
    def total_pages(self) -> int:
        return ceil(self.total_count / self.page_size) if self.page_size else 0

    @computed_field
    @property
    def has_previous_page(self) -> bool:
        return self.page_number > 1

    @computed_field
    @property
    def has_next_page(self) -> bool:
        return self.page_number < self.total_pages
```

---

## Template: Join query with nested children (avoid N+1)

```python
# src/<package>/application/orders/get_order_with_items/query.py
from collections import OrderedDict

from sqlalchemy import text


class OrderItemResponse(BaseModel):
    item_id: UUID
    item_name: str
    sort_order: int


class OrderDetailResponse(BaseModel):
    id: UUID
    name: str
    description: str | None
    items: list[OrderItemResponse] = []


@dataclass(frozen=True, slots=True)
class GetOrderWithItemsQuery(IQuery["OrderDetailResponse | None"]):
    id: UUID


class GetOrderWithItemsQueryHandler:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def handle(self, query: GetOrderWithItemsQuery) -> Result[OrderDetailResponse | None]:
        # ONE round trip with a LEFT JOIN; group child rows in Python (Dapper
        # multi-mapping becomes a plain dict aggregation — clearer, no splitOn).
        sql = text("""
            SELECT o.id, o.name, o.description,
                   i.id AS item_id, i.name AS item_name, i.sort_order
            FROM orders o
            LEFT JOIN order_items i ON i.order_id = o.id
            WHERE o.id = :id
            ORDER BY i.sort_order ASC
        """)
        async with self._db.connect() as conn:
            rows = (await conn.execute(sql, {"id": query.id})).mappings().all()

        if not rows:
            return Result.ok(None)

        head = rows[0]
        order = OrderDetailResponse(id=head["id"], name=head["name"],
                                    description=head["description"], items=[])
        for r in rows:
            if r["item_id"] is not None:
                order.items.append(OrderItemResponse(
                    item_id=r["item_id"], item_name=r["item_name"], sort_order=r["sort_order"]))
        return Result.ok(order)
```

---

## Template: Query caching behavior (the `IQueryInterceptor` equivalent)

```python
# src/<package>/application/behaviors/query_caching.py
from __future__ import annotations

from datetime import timedelta
from typing import Protocol, runtime_checkable

from pydantic import TypeAdapter

from ..abstractions.messaging import Next
from ...domain.abstractions.result import Result


@runtime_checkable
class ICacheableQuery(Protocol):
    @property
    def cache_key(self) -> str: ...
    @property
    def cache_ttl(self) -> timedelta: ...


def make_query_caching_behavior(cache):  # cache: redis.asyncio.Redis-like
    async def behavior(request: object, next: Next) -> Result:
        if not isinstance(request, ICacheableQuery):
            return await next()
        key = request.cache_key
        if (cached := await cache.get(key)) is not None:
            return Result.ok(cached)            # deserialize per your serializer
        result = await next()
        if result.is_success:
            await cache.set(key, result.value, ex=int(request.cache_ttl.total_seconds()))
        return result
    return behavior
```

Register it as a Mediator behavior (see `02-cqrs-command-generator`). Only queries declaring `cache_key`/`cache_ttl` are cached.

---

## Template: FastAPI endpoints for queries

```python
# src/<package>/api/users/query_endpoints.py
from fastapi import APIRouter, Depends, HTTPException, Query, status

router = APIRouter(prefix="/api/users", tags=["Users"])


@router.get("")
async def get_all(mediator: Mediator = Depends(get_mediator)) -> list[UserListResponse]:
    return (await mediator.send(GetAllUsersQuery())).value


@router.get("/{user_id}")
async def get_by_id(user_id: UUID, mediator: Mediator = Depends(get_mediator)) -> UserResponse:
    result = await mediator.send(GetUserByIdQuery(user_id))
    dto = result.value          # query can't "fail"; None means not found
    if dto is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return dto


@router.get("/paged")
async def get_paged(
    page_number: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search_term: str | None = None,
    mediator: Mediator = Depends(get_mediator),
) -> PagedList[UserResponse]:
    return (await mediator.send(GetUsersPagedQuery(page_number, page_size, search_term))).value
```

(FastAPI validates `page_number`/`page_size` at the boundary via `Query(..., ge=, le=)` — the lightweight read-side counterpart to a full validator.)

---

## SQL Best Practices

```sql
-- Parameterized always (bound params, never string interpolation)
SELECT id, name FROM users WHERE name = :name

-- Single JOIN instead of N+1
SELECT p.id, p.name, c.id AS child_id, c.name AS child_name
FROM parent p LEFT JOIN child c ON c.parent_id = p.id WHERE p.id = :id

-- CTEs for complex logic / top-N-per-group
WITH ranked AS (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY category_id ORDER BY score DESC) AS rnk
  FROM items
)
SELECT * FROM ranked WHERE rnk <= 3 ORDER BY category_id, rnk;
```

---

## Critical Rules

1. **Queries never modify state** — read-only.
2. **Use SQLAlchemy Core for reads** — skip ORM tracking; raw, tuned SQL.
3. **Return Pydantic DTOs, never domain entities.**
4. **Bound parameters only** (`:name`) — never f-string SQL (injection).
5. **`snake_case` straight-through** — no `AS PascalCase` aliasing needed.
6. **Connections auto-return to the pool** — use the `Database.connect()` context manager.
7. **One JOIN, group in Python** — avoid N+1.
8. **Validate pagination** at the boundary (`Query(ge=, le=)`) and/or via a validator.
9. **CTEs for complex logic** — readable over nested subqueries.
10. **`None` means not-found** — the API layer maps it to 404.

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: using the ORM for a heavy read (loads + tracks objects)
user = (await session.execute(
    select(User).options(selectinload(User.children)).where(User.id == query.id)
)).scalar_one_or_none()

# ✅ CORRECT: Core projection straight into a DTO
row = (await conn.execute(text("SELECT ... WHERE id = :id"), {"id": query.id})).mappings().first()

# ❌ WRONG: f-string SQL (injection)
sql = text(f"SELECT * FROM users WHERE name = '{name}'")
# ✅ CORRECT: bound parameter
sql = text("SELECT * FROM users WHERE name = :name")
await conn.execute(sql, {"name": name})

# ❌ WRONG: returning a domain entity
class GetUserQuery(IQuery[User]): ...
# ✅ CORRECT: return a response DTO
class GetUserQuery(IQuery["UserResponse | None"]): ...
```

---

## Related Skills

- `02-cqrs-command-generator` — write-side commands + the Mediator
- `19-sql-query-builder` — advanced SQLAlchemy Core / raw SQL patterns
- `06-sqlalchemy-configuration` — the ORM used on the write side
- `23-postgresql-best-practices` — indexing & query tuning
