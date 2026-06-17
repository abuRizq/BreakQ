---
name: specification-pattern
description: "Encapsulates query logic as composable, reusable, testable Specification objects, evaluated into SQLAlchemy selects. Supports criteria, eager-load includes, ordering, and pagination — the EF Core ISpecification<T> equivalent."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: SQLAlchemy 2.0
pattern: Specification / Query Object
---

# Specification Pattern (Python)

## Overview

A Specification captures *which* rows you want, separate from *how* they're fetched:

- **Reusable** — define `ActiveOrders()` once, use everywhere.
- **Composable** — combine with `&` (AND) / `|` (OR) / `~` (NOT).
- **Testable** — assert on the criteria without a database.
- **Evaluator** — turns a spec into a SQLAlchemy `Select`.

| EF Core | Python |
|---------|--------|
| `Expression<Func<T,bool>> Criteria` | a list of SQLAlchemy `ColumnElement[bool]` clauses |
| `Includes` (lambda) | relationship attributes for `selectinload`/`joinedload` |
| `OrderBy`/`OrderByDescending` | a column expression + `desc` flag |
| `Take`/`Skip`/`IsPagingEnabled` | `limit`/`offset` |
| `SpecificationEvaluator.GetQuery` | `apply_spec(model, spec) -> Select` |

---

## The Specification

```python
# src/<package>/domain/abstractions/specification.py
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import ColumnElement, and_, not_, or_


@dataclass(slots=True)
class Specification:
    """Composable query criteria. ``criteria`` are SQLAlchemy boolean clauses
    (e.g. ``Order.is_active.is_(True)``); they import SQLAlchemy, so concrete
    specs live in infrastructure (or accept the mapped class as a param)."""

    criteria: list[ColumnElement[bool]] = field(default_factory=list)
    includes: list[Any] = field(default_factory=list)     # relationship attrs
    order_by: ColumnElement | None = None
    order_desc: bool = False
    skip: int | None = None
    take: int | None = None

    @property
    def is_paging_enabled(self) -> bool:
        return self.take is not None

    # ── composition ──────────────────────────────────────────────────────
    def __and__(self, other: "Specification") -> "Specification":
        return _combine(self, other, and_)

    def __or__(self, other: "Specification") -> "Specification":
        return _combine(self, other, or_)

    def __invert__(self) -> "Specification":
        merged = and_(*self.criteria) if self.criteria else None
        spec = Specification(includes=list(self.includes),
                             order_by=self.order_by, order_desc=self.order_desc,
                             skip=self.skip, take=self.take)
        if merged is not None:
            spec.criteria = [not_(merged)]
        return spec


def _combine(a: Specification, b: Specification, op) -> Specification:
    clause = op(and_(*a.criteria) if a.criteria else None,
                and_(*b.criteria) if b.criteria else None)
    return Specification(
        criteria=[clause],
        includes=[*a.includes, *b.includes],
        order_by=a.order_by or b.order_by,
        order_desc=a.order_desc or b.order_desc,
        skip=a.skip if a.skip is not None else b.skip,
        take=a.take if a.take is not None else b.take,
    )
```

---

## Concrete specifications (factory functions)

```python
# src/<package>/infrastructure/specs/order_specs.py
from sqlalchemy.orm import selectinload

from ...domain.abstractions.specification import Specification
from ...domain.orders.order import Order


def active_orders() -> Specification:
    return Specification(criteria=[Order.is_active.is_(True)], order_by=Order.name)


def orders_by_org(org_id, *, include_items: bool = False) -> Specification:
    spec = Specification(
        criteria=[Order.organization_id == org_id, Order.is_active.is_(True)],
        order_by=Order.name,
    )
    if include_items:
        spec.includes.append(selectinload(Order.items))
    return spec


def orders_paged(page_number: int, page_size: int, search: str | None = None) -> Specification:
    criteria = [Order.name.ilike(f"%{search}%")] if search else [Order.is_active.is_(True)]
    return Specification(criteria=criteria, order_by=Order.created_at, order_desc=True,
                         skip=(page_number - 1) * page_size, take=page_size)


# composition: active AND in-org, reusing the building blocks
def active_in_org(org_id) -> Specification:
    return active_orders() & orders_by_org(org_id)
```

---

## The evaluator

```python
# src/<package>/infrastructure/specs/evaluator.py
from sqlalchemy import Select, select

from ...domain.abstractions.specification import Specification


def apply_spec(model, spec: Specification) -> Select:
    stmt = select(model)
    if spec.criteria:
        stmt = stmt.where(*spec.criteria)             # implicit AND across clauses
    for include in spec.includes:
        stmt = stmt.options(include)                  # selectinload(...) / joinedload(...)
    if spec.order_by is not None:
        stmt = stmt.order_by(spec.order_by.desc() if spec.order_desc else spec.order_by)
    if spec.is_paging_enabled:
        stmt = stmt.offset(spec.skip or 0).limit(spec.take)
    return stmt
```

---

## Repository integration

```python
class OrderRepository(Repository[Order], IOrderRepository):
    async def list_spec(self, spec: Specification) -> list[Order]:
        return list((await self._session.execute(apply_spec(Order, spec))).scalars().all())

    async def first_spec(self, spec: Specification) -> Order | None:
        return (await self._session.execute(apply_spec(Order, spec))).scalars().first()

    async def count_spec(self, spec: Specification) -> int:
        from sqlalchemy import func, select
        inner = apply_spec(Order, spec).order_by(None).subquery()
        return (await self._session.execute(select(func.count()).select_from(inner))).scalar_one()
```

---

## Usage in a handler

```python
async def handle(self, query: GetOrdersQuery) -> Result[list[OrderResponse]]:
    spec = orders_by_org(query.organization_id, include_items=True)
    orders = await self._orders.list_spec(spec)
    return Result.ok([OrderResponse.from_entity(o) for o in orders])
```

> For pure read projections that don't need domain objects, prefer the Core read path (`03-cqrs-query-generator`). Specifications shine when you must load **aggregates** (write side) with reusable, composable criteria.

---

## Critical Rules

1. **Criteria are SQLAlchemy clauses** — concrete specs reference the mapped class, so they live in infrastructure (the domain `Specification` base stays generic).
2. **Compose with `&`/`|`/`~`** — build small specs, combine them.
3. **Include relationships explicitly** (`selectinload`) — never rely on lazy loading (async).
4. **One evaluator** translates spec → `Select`; repositories don't re-implement it.
5. **`count_spec` strips ordering/paging** before counting.
6. **Keep specs side-effect-free and testable.**
7. **Don't over-fetch** — only add the includes a use case needs.

---

## Related Skills

- `05-repository-pattern` — repositories that consume specs
- `03-cqrs-query-generator` — Core read path for projections
- `06-sqlalchemy-configuration` — the mapped classes specs query
