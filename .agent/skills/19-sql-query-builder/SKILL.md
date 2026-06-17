---
name: sql-query-builder
description: "High-performance read queries with SQLAlchemy Core / raw parameterized SQL (the Dapper equivalent). Covers single-row & list projections into Pydantic DTOs, join grouping, dynamic filtering, pagination, CTEs, and injection-safe parameter binding."
version: 2.0.0
language: Python
framework: Python 3.11+
dependencies: SQLAlchemy 2.0 (Core), asyncpg, Pydantic
---

# SQL Query Builder (Python)

## Overview

The read side uses **SQLAlchemy Core** (`text(...)` for hand-tuned SQL, or the `select()` builder for dynamic queries) — the Pythonic counterpart of Dapper: raw SQL control, parameterized, minimal overhead, no ORM identity map.

| Dapper | SQLAlchemy Core |
|--------|-----------------|
| `QueryAsync<T>` | `(await conn.execute(stmt)).mappings().all()` → list of DTOs |
| `QueryFirstOrDefaultAsync<T>` | `.mappings().first()` |
| `ExecuteScalarAsync<T>` | `.scalar_one()` / `.scalar()` |
| `QueryMultipleAsync` | multiple `execute` calls (or `await asyncio.gather`) |
| multi-mapping + `splitOn` | one JOIN + group rows in Python |
| `@Param` | `:param` bound parameters (never f-strings) |
| `AS PascalCase` aliasing | not needed — `snake_case` maps straight to Pydantic |

Use the shared `Database` connection helper from `03-cqrs-query-generator`.

---

## Template: Single-row projection

```python
# src/<package>/application/orders/get_order_by_id/query.py
from sqlalchemy import text

from ....domain.abstractions.error import Error
from ....domain.abstractions.result import Result


class OrderResponse(BaseModel):
    id: UUID
    name: str
    is_active: bool
    created_at: datetime
    organization_id: UUID
    organization_name: str


class GetOrderByIdQueryHandler:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def handle(self, query: GetOrderByIdQuery) -> Result[OrderResponse]:
        sql = text("""
            SELECT o.id, o.name, o.is_active, o.created_at,
                   org.id AS organization_id, org.name AS organization_name
            FROM "order" o
            JOIN organization org ON o.organization_id = org.id
            WHERE o.id = :id
        """)
        async with self._db.connect() as conn:
            row = (await conn.execute(sql, {"id": query.id})).mappings().first()
        if row is None:
            return Result.fail(Error("Order.NotFound", "Order not found"))
        return Result.ok(OrderResponse.model_validate(dict(row)))
```

---

## Template: Join → grouped children (no N+1, no `splitOn`)

```python
async def handle(self, query: GetOrderWithItemsQuery) -> Result[OrderDetailResponse | None]:
    sql = text("""
        SELECT o.id, o.name,
               i.id AS item_id, i.name AS item_name, i.sort_order
        FROM "order" o
        LEFT JOIN order_item i ON i.order_id = o.id
        WHERE o.id = :id
        ORDER BY i.sort_order
    """)
    async with self._db.connect() as conn:
        rows = (await conn.execute(sql, {"id": query.id})).mappings().all()
    if not rows:
        return Result.ok(None)

    head = rows[0]
    order = OrderDetailResponse(id=head["id"], name=head["name"], items=[])
    order.items = [
        OrderItemResponse(item_id=r["item_id"], item_name=r["item_name"], sort_order=r["sort_order"])
        for r in rows if r["item_id"] is not None
    ]
    return Result.ok(order)
```

---

## Template: Dynamic filtering + pagination (the safe way)

Build dynamic queries with the **`select()` builder** so conditions are composed as objects, never strings:

```python
from sqlalchemy import Table, func, select


async def handle(self, query: SearchOrdersQuery) -> Result[PagedList[OrderResponse]]:
    orders: Table = self._tables.order            # reflected/declared Core Table
    conditions = []
    if query.search_term:
        pat = f"%{query.search_term}%"
        conditions.append(orders.c.name.ilike(pat) | orders.c.description.ilike(pat))
    if query.organization_id is not None:
        conditions.append(orders.c.organization_id == query.organization_id)
    if query.is_active is not None:
        conditions.append(orders.c.is_active.is_(query.is_active))

    base = select(orders).where(*conditions)       # implicit AND; all values bound
    offset = (query.page_number - 1) * query.page_size

    async with self._db.connect() as conn:
        total = (await conn.execute(
            select(func.count()).select_from(base.subquery()))).scalar_one()
        rows = (await conn.execute(
            base.order_by(orders.c.created_at.desc())
                .limit(query.page_size).offset(offset))).mappings().all()

    items = [OrderResponse.model_validate(dict(r)) for r in rows]
    return Result.ok(PagedList(items=items, page_number=query.page_number,
                               page_size=query.page_size, total_count=total))
```

If you prefer raw SQL for a dynamic query, gate each fragment on a bound param so the SQL string stays constant:

```python
sql = text("""
    SELECT id, name FROM "order"
    WHERE (:search IS NULL OR name ILIKE :search)
      AND (:org_id IS NULL OR organization_id = :org_id)
    ORDER BY created_at DESC LIMIT :limit OFFSET :offset
""")  # the SQL text never changes — only the bound values do
```

---

## Template: CTE / window functions

```python
sql = text("""
    WITH ranked AS (
        SELECT e.*, ROW_NUMBER() OVER (PARTITION BY e.category_id ORDER BY e.score DESC) AS rnk
        FROM entity e
        WHERE e.organization_id = :org_id
    )
    SELECT r.id, r.name, r.score, r.rnk, c.name AS category_name
    FROM ranked r JOIN category c ON r.category_id = c.id
    WHERE r.rnk <= 3
    ORDER BY c.name, r.rnk
""")
rows = (await conn.execute(sql, {"org_id": org_id})).mappings().all()
```

---

## Critical Rules

1. **Always bind parameters** (`:name` / builder expressions) — never f-string user input.
2. **Connections via the `Database` context manager** — auto-returned to the pool.
3. **No column aliasing needed** — `snake_case` maps straight into Pydantic.
4. **One JOIN + Python grouping** for nested data — no N+1.
5. **CTEs/window functions** for complex analytics — readable, set-based.
6. **`LIMIT/OFFSET`** for pagination; count via a subquery with ordering stripped.
7. **`ILIKE`** for case-insensitive Postgres search (back it with a trigram index — `23-postgresql`).
8. **Return Pydantic DTOs**, never domain entities.
9. **Builder for dynamic queries**, `text()` for static hand-tuned SQL — both parameterized.
10. **Reads use Core, writes use the ORM** (`05-repository-pattern`).

---

## Anti-Patterns to Avoid

```python
# ❌ WRONG: f-string interpolation (SQL injection)
sql = text(f"SELECT * FROM \"order\" WHERE name = '{name}'")
# ✅ CORRECT
sql = text('SELECT * FROM "order" WHERE name = :name'); await conn.execute(sql, {"name": name})

# ❌ WRONG: building a WHERE by concatenating user fragments
where = "1=1" + (f" AND name='{term}'" if term else "")
# ✅ CORRECT: compose select().where(...) with bound expressions

# ❌ WRONG: ORM load for a heavy read-only report
rows = (await session.execute(select(Order).options(selectinload(...)))).scalars().all()
# ✅ CORRECT: Core projection into a DTO
```

---

## Related Skills

- `03-cqrs-query-generator` — query handler structure + the `Database` helper
- `05-repository-pattern` — ORM for the write side
- `23-postgresql-best-practices` — indexes for ILIKE/JSONB/pagination
